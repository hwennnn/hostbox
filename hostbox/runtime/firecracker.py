import asyncio
import fcntl
import fnmatch
import functools
import json
import os
import shutil
import signal
import subprocess
import time
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import httpx

from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.runtime import agent_client as wire
from hostbox.runtime import base, uid_claims
from hostbox.runtime.held_output import HeldOutput

BOOT_ARGS = Path(__file__).parents[2] / "templates" / "kernel" / "boot-args"
SLICE = Path("/sys/fs/cgroup/hostbox.slice")
VMM_MEM_MIB, PIDS_MAX, OVERHEAD_MIB, MIN_MEM_MIB = 64, 64, 12, 256
GUEST_UID, BOOT_SECONDS, FLUSH_SECONDS, SNAPSHOT_SECONDS = 1000, 30, 5, 300
CONNECT_SECONDS = 5
CPU_PERIOD_USEC, CPU_WEIGHT, VMM_NOFILE = 100_000, 100, 1024
DRIVE_BYTES_PER_SECOND, DRIVE_OPS_PER_SECOND = 50 * 2**20, 2000
HOMES = {"agent": "/data/home", "desktop": "/data/desktop", "init": "/"}
PHASES: dict[str, Literal["starting", "ready", "exited"]] = {
    "booting": "starting",
    "loading": "starting",
    "paused": "starting",
    "ready": "ready",
    "suspended": "starting",
}
SETTLE = "while stat -c %u /proc/[0-9]* 2>&- | grep -qxE '100[02]'; do sleep 0.05; done"
LOAD = {
    "snapshot_path": "state",
    "mem_backend": {"backend_type": "File", "backend_path": "mem"},
    "resume_vm": False,
}
SNAPSHOT = {"snapshot_type": "Full", "snapshot_path": "state", "mem_file_path": "mem"}
COPY = ("cp", "--reflink=auto", "--sparse=auto")


def rate_limiter() -> dict[str, dict[str, int]]:
    return {
        "bandwidth": {"size": DRIVE_BYTES_PER_SECOND, "refill_time": 1000},
        "ops": {"size": DRIVE_OPS_PER_SECOND, "refill_time": 1000},
    }


def vm_config(spec: base.InstanceSpec, boot_args: str) -> dict[str, Any]:
    return {
        "boot-source": {"kernel_image_path": "vmlinux", "boot_args": boot_args},
        "drives": [
            {
                "drive_id": "rootfs",
                "path_on_host": "rootfs",
                "is_root_device": True,
                "is_read_only": True,
                "rate_limiter": rate_limiter(),
            },
            {
                "drive_id": "data",
                "path_on_host": "data",
                "is_root_device": False,
                "is_read_only": False,
                "cache_type": "Writeback",
                "rate_limiter": rate_limiter(),
            },
        ],
        "machine-config": {"vcpu_count": spec.vcpus, "mem_size_mib": spec.mem_mib},
        "vsock": {"guest_cid": 3, "uds_path": "v.sock"},
    }


def jailer_args(
    jailer: str, firecracker: str, base_dir: str, uid: int, mem_mib: int, vcpus: int,
    *vmm_args: str,
) -> list[str]:  # fmt: skip
    limit = (mem_mib + VMM_MEM_MIB) * 2**20
    return [
        jailer,
        "--id", str(uid),
        "--exec-file", firecracker,
        "--uid", str(uid),
        "--gid", str(uid),
        "--chroot-base-dir", base_dir,
        "--cgroup-version", "2",
        "--parent-cgroup", SLICE.name,
        "--cgroup", f"memory.max={limit}",
        "--cgroup", f"pids.max={PIDS_MAX}",
        "--cgroup", f"cpu.max={vcpus * CPU_PERIOD_USEC} {CPU_PERIOD_USEC}",
        "--cgroup", f"cpu.weight={CPU_WEIGHT}",
        "--resource-limit", f"no-file={VMM_NOFILE}",
        "--netns", f"/var/run/netns/hostbox-{uid}",
        "--daemonize",
        "--",
        "--api-sock", "fc.sock",
        *vmm_args,
    ]  # fmt: skip


def _declared(method):
    @functools.wraps(method)
    async def translated(*args, **kwargs):
        try:
            return await method(*args, **kwargs)
        except OSError as error:
            raise base.RuntimeUnavailable(repr(error)) from error

    return translated


def _listed(folder: Path, pattern: str) -> list[Path]:
    with suppress(FileNotFoundError):
        return [p for p in folder.iterdir() if fnmatch.fnmatch(p.name, pattern)]
    return []


def _sized(folder: Path, pattern: str) -> list[tuple[Path, os.stat_result]]:
    found = []
    for path in sorted(_listed(folder, pattern)):
        with suppress(FileNotFoundError):
            found.append((path, path.stat()))
    return found


def _sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _run(*argv: object) -> None:
    done = subprocess.run(
        [str(word) for word in argv],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    if done.returncode:
        raise base.RuntimeUnavailable(f"{argv[0]}: {done.stderr.strip()[-300:]}")


@dataclass(frozen=True)
class _Vm:
    instance_id: str
    machine_id: str
    uid: int
    run: str
    env: dict[str, str]
    started_at: str
    phase: str
    mem_mib: int


class _Exec(HeldOutput):
    def __init__(self, reader, writer, timeout_seconds):
        super().__init__()
        self.writer = writer
        self.ended = asyncio.create_task(self.follow(reader, timeout_seconds))

    async def follow(self, reader, timeout_seconds) -> base.ExitStatus:
        left = timeout_seconds + FLUSH_SECONDS
        try:
            while True:
                begun = time.monotonic()
                async with asyncio.timeout(left):
                    kind, data = await wire.read_frame(reader)
                left -= time.monotonic() - begun
                if kind == wire.EXIT:
                    return wire.parse_exit(data)
                await self.hold("stdout" if kind == wire.STDOUT else "stderr", data)
        except base.RuntimeUnavailable:
            return base.ExitStatus(137, 9, False, False)
        except TimeoutError:
            await self.kill()
            return base.ExitStatus(124, None, True, False)
        finally:
            self.writer.close()
            self.chunks.put_nowait(None)

    async def kill(self) -> None:
        if not self.writer.is_closing():
            self.writer.write(wire.frame(wire.KILL))


class FirecrackerRuntime:
    kind = "firecracker"

    def __init__(
        self,
        install_id: str,
        root: Path,
        jailer: str = "jailer",
        firecracker: str = "firecracker",
    ) -> None:
        self.install_id, self.root = install_id, root
        self.owner = str((root / "installs" / install_id).resolve())
        self.jailer, self.firecracker = shutil.which(jailer), shutil.which(firecracker)
        if self.jailer is None or self.firecracker is None:
            raise base.RuntimeUnavailable("jailer and firecracker must be on PATH")
        self.boot_args = BOOT_ARGS.read_text().strip()
        self.installs, self.templates = root / "installs", root / "templates"
        self.jails = root / "jail"
        self.disks = self.installs / install_id / "disks"
        self.images = self.installs / install_id / "images"
        self.snapshots = self.installs / install_id / "snapshots"
        self.records = self.installs / install_id / "instances"
        self.blanks = root / "blank"
        self.locks: dict[str, int] = {}
        for folder in (
            self.disks, self.images, self.snapshots, self.records, self.blanks,
        ):  # fmt: skip
            folder.mkdir(parents=True, exist_ok=True)
        (self.jails / "firecracker").mkdir(parents=True, exist_ok=True)
        for vm in self._vms():
            if self._alive(vm):
                with suppress(base.DiskBusy):
                    self._lock(vm.machine_id)

    def capabilities(self) -> Capabilities:
        return Capabilities(True, False, True, False, OVERHEAD_MIB)

    def _reached(self, step: Literal["load", "removal"]) -> None:
        pass

    def _disk(self, machine_id: str) -> Path:
        return self.disks / f"{machine_id}.ext4"

    def _snapshot(self, snapshot_id: str) -> Path:
        return self.snapshots / f"{snapshot_id}.ext4"

    def _jail(self, vm: _Vm) -> Path:
        return self.jails / "firecracker" / str(vm.uid) / "root"

    def _group(self, vm: _Vm) -> Path:
        return SLICE / str(vm.uid)

    def _record(self, instance_id: str) -> Path:
        return self.records / f"{instance_id}.json"

    def _read(self, instance_id: str) -> _Vm | None:
        with suppress(FileNotFoundError):
            return _Vm(**json.loads(self._record(instance_id).read_text()))
        return None

    def _vms(self) -> list[_Vm]:
        found = [self._read(path.stem) for path in _listed(self.records, "*.json")]
        return [vm for vm in found if vm is not None]

    def _save(self, vm: _Vm) -> _Vm:
        path = self._record(vm.instance_id)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(asdict(vm)))
        temporary.rename(path)
        return vm

    def _owns(self, vm: _Vm) -> bool:
        with suppress(FileNotFoundError):
            return os.readlink(uid_claims.CLAIMS / str(vm.uid)) == self.owner
        return False

    def _alive(self, vm: _Vm) -> bool:
        with suppress(FileNotFoundError):
            procs = self._group(vm) / "cgroup.procs"
            return self._owns(vm) and bool(procs.read_text())
        return False

    def _lock(self, machine_id: str) -> None:
        descriptor = os.open(self._disk(machine_id), os.O_RDONLY | os.O_CLOEXEC)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as busy:
            os.close(descriptor)
            raise base.DiskBusy(machine_id) from busy
        self.locks[machine_id] = descriptor

    def _unlock(self, machine_id: str) -> None:
        if (descriptor := self.locks.pop(machine_id, None)) is not None:
            os.close(descriptor)

    def _foreign(self) -> list[Path]:
        return [p for p in self.installs.iterdir() if p.name != self.install_id]

    def _refuse_foreign(self, machine_id: str) -> None:
        for other in self._foreign():
            disk = other / "disks" / f"{machine_id}.ext4"
            if disk.exists() or (other / "images" / machine_id).exists():
                raise base.DiskBusy(machine_id)

    @_declared
    async def list_templates(self) -> list[Template]:
        files = sorted(_sized(self.templates, "*-*.ext4"), key=lambda f: f[1].st_mtime)
        newest = dict(path.stem.rsplit("-", 1) for path, _ in files)
        return [
            Template(
                id=id, version=hexdigest[:12], digest=f"sha256:{hexdigest}",
                desktop=False, min_mem_mib=MIN_MEM_MIB,
            )
            for id, hexdigest in newest.items()
        ]  # fmt: skip

    def _rootfs(self, digest: str) -> Path:
        hexdigest = digest.removeprefix("sha256:")
        for path in self.templates.glob(f"*-{hexdigest}.ext4"):
            return path
        raise base.RuntimeUnavailable(f"no template {digest}")

    def _kernel(self) -> Path:
        kernels = self.templates.glob("vmlinux-*")
        newest = max(kernels, key=lambda path: path.stat().st_mtime, default=None)
        if newest is None:
            raise base.RuntimeUnavailable(f"no kernel in {self.templates}")
        return newest

    def _blank(self, size_gib: int) -> Path:
        blank = self.blanks / f"{size_gib}.ext4"
        if not blank.exists():
            tree = self.blanks / f"tree-{uuid4().hex}"
            (tree / "home").mkdir(parents=True)
            os.chown(tree / "home", GUEST_UID, GUEST_UID)
            temporary = blank.with_suffix(f".{tree.name}")
            with temporary.open("wb") as file:
                file.truncate(size_gib * 2**30)
            owner = f"root_owner={GUEST_UID}:{GUEST_UID}"
            _run("mkfs.ext4", "-q", "-F", "-m", "0", "-E", owner, "-d", tree, temporary)
            shutil.rmtree(tree)
            temporary.rename(blank)
        return blank

    def _make_disk(self, machine_id: str, size_gib: int, source: str | None) -> None:
        disk = self._disk(machine_id)
        temporary = disk.with_suffix(".tmp")
        if source is None:
            _run("cp", "--sparse=always", self._blank(size_gib), temporary)
        else:
            _run(*COPY, self._snapshot(source), temporary)
            if temporary.stat().st_size < size_gib * 2**30:
                os.truncate(temporary, size_gib * 2**30)
        temporary.rename(disk)

    @_declared
    async def ensure_disk(self, machine_id, size_gib, source) -> None:
        self._refuse_foreign(machine_id)
        if self._disk(machine_id).exists():
            return
        if source is not None and not self._snapshot(source).exists():
            raise base.DiskMissing(machine_id)
        await asyncio.to_thread(self._make_disk, machine_id, size_gib, source)

    @_declared
    async def remove_disk(self, machine_id: str) -> None:
        if any(vm.machine_id == machine_id for vm in self._vms()):
            raise base.DiskBusy(machine_id)
        self._disk(machine_id).unlink(missing_ok=True)
        self._disk(machine_id).with_suffix(".tmp").unlink(missing_ok=True)

    @_declared
    async def list_disks(self) -> list[base.DiskInfo]:
        files = _sized(self.disks, "*.ext4")
        return [base.DiskInfo(path.stem, stat.st_size) for path, stat in files]

    @_declared
    async def measure_disks(self) -> dict[str, int]:
        files = _sized(self.disks, "*.ext4")
        return {path.stem: stat.st_blocks * 512 for path, stat in files}

    def _keep_snapshot(self, machine_id: str, snapshot_id: str) -> None:
        path = self._snapshot(snapshot_id)
        temporary = path.with_suffix(".tmp")
        try:
            _run(*COPY, self._disk(machine_id), temporary)
            _sync(temporary)
            temporary.rename(path)
        finally:
            temporary.unlink(missing_ok=True)
        _sync(self.snapshots)

    def _keep_locked(self, machine_id: str, snapshot_id: str) -> None:
        """The thread owns the lock: cancelling the await does not stop the copy."""
        self._lock(machine_id)
        try:
            self._keep_snapshot(machine_id, snapshot_id)
        finally:
            self._unlock(machine_id)

    def _refuse_save(self, machine_id: str, snapshot_id: str) -> None:
        self._refuse_foreign(machine_id)
        for other in self._foreign():
            if _listed(other / "snapshots", f"{snapshot_id}.*"):
                raise base.DiskBusy(machine_id)
        if not self._disk(machine_id).exists():
            raise base.DiskMissing(machine_id)
        if any(vm.machine_id == machine_id for vm in self._vms()):
            raise base.DiskBusy(machine_id)

    @_declared
    async def save_snapshot(self, machine_id: str, snapshot_id: str) -> int:
        path = self._snapshot(snapshot_id)
        if not path.exists():
            self._refuse_save(machine_id, snapshot_id)
            await asyncio.to_thread(self._keep_locked, machine_id, snapshot_id)
        return path.stat().st_blocks * 512

    @_declared
    async def remove_snapshot(self, snapshot_id: str) -> None:
        self._snapshot(snapshot_id).unlink(missing_ok=True)
        self._snapshot(snapshot_id).with_suffix(".tmp").unlink(missing_ok=True)

    @_declared
    async def list_snapshots(self) -> list[base.SnapshotInfo]:
        files = _sized(self.snapshots, "*.ext4")
        return [base.SnapshotInfo(p.stem, s.st_blocks * 512) for p, s in files]

    def _launch(self, vm: _Vm, spec: base.InstanceSpec) -> None:
        jail = self._jail(vm)
        jail.mkdir()
        os.link(self._kernel(), jail / "vmlinux")
        os.link(self._rootfs(spec.template_digest), jail / "rootfs")
        os.link(self._disk(vm.machine_id), jail / "data")
        os.chown(jail / "data", vm.uid, vm.uid)
        vmm_args: tuple[str, ...] = ()
        if spec.restore:
            for name in ("state", "mem"):
                os.link(self.images / vm.machine_id / name, jail / name)
                os.chown(jail / name, vm.uid, vm.uid)
        else:
            (jail / "vm.json").write_text(json.dumps(vm_config(spec, self.boot_args)))
            os.chown(jail / "vm.json", vm.uid, vm.uid)
            vmm_args = ("--config-file", "vm.json")
        _run("ip", "netns", "add", f"hostbox-{vm.uid}")
        _run(*jailer_args(
            self.jailer, self.firecracker, str(self.jails), vm.uid, spec.mem_mib,
            spec.vcpus, *vmm_args,
        ))  # fmt: skip

    def _claim_uid(self) -> int:
        uid_claims.CLAIMS.mkdir(parents=True, exist_ok=True)
        for uid in uid_claims.microvm_uids():
            folder = self.jails / "firecracker" / str(uid)
            with suppress(FileExistsError):
                folder.mkdir()
                claimed = False
                try:
                    claimed = uid_claims.claim(uid, self.owner)
                finally:
                    if not claimed:
                        folder.rmdir()
                if claimed:
                    return uid
        raise base.RuntimeUnavailable("no guest uid is free")

    async def _start(self, spec: base.InstanceSpec) -> _Vm:
        machine = spec.machine_id
        self._refuse_foreign(machine)
        if not self._disk(machine).exists():
            raise base.DiskMissing(machine)
        if spec.restore and not (self.images / machine).exists():
            raise base.ImageMissing(machine)
        if any(vm.machine_id == machine for vm in self._vms()):
            raise base.DiskBusy(machine)
        self._lock(machine)
        try:
            uid = self._claim_uid()
        except (OSError, base.RuntimeUnavailable):
            self._unlock(machine)
            raise
        phase = "loading" if spec.restore else "booting"
        vm = _Vm(
            spec.instance_id, machine, uid, spec.run, spec.env,
            datetime.now(UTC).isoformat(), phase, spec.mem_mib,
        )  # fmt: skip
        try:
            self._save(vm)
            await asyncio.to_thread(self._launch, vm, spec)
        except (base.RuntimeUnavailable, OSError):
            await asyncio.to_thread(self._reclaim, vm)
            raise
        if not spec.restore:
            return vm
        await self._api(vm, "PUT", "/snapshot/load", LOAD)
        vm = self._save(replace(vm, phase="paused"))
        self._reached("load")
        return vm

    async def _api(self, vm: _Vm, method: str, path: str, body: dict) -> None:
        socket = str(self._jail(vm) / "fc.sock")
        transport = httpx.AsyncHTTPTransport(uds=socket, verify=False)
        async with httpx.AsyncClient(
            transport=transport, timeout=SNAPSHOT_SECONDS, trust_env=False
        ) as client:
            deadline = time.monotonic() + BOOT_SECONDS
            while True:
                try:
                    reply = await client.request(method, f"http://x{path}", json=body)
                    break
                except httpx.TransportError as error:
                    if time.monotonic() > deadline or not self._alive(vm):
                        raise base.RuntimeUnavailable(str(error)) from error
                    await asyncio.sleep(0.002)
        if reply.status_code >= 300:
            raise base.RuntimeUnavailable(f"{path}: {reply.text[:300]}")

    def _drop_image(self, machine_id: str) -> None:
        doomed = self.images / f".{machine_id}"
        shutil.rmtree(doomed, ignore_errors=True)
        with suppress(FileNotFoundError):
            (self.images / machine_id).rename(doomed)
        _sync(self.images)
        shutil.rmtree(doomed, ignore_errors=True)

    def _unlink_image(self, vm: _Vm) -> None:
        self._drop_image(vm.machine_id)
        jail = self._jail(vm)
        for name in ("state", "mem"):
            (jail / name).unlink(missing_ok=True)
        _sync(jail)

    async def _resume(self, vm: _Vm) -> _Vm:
        await asyncio.to_thread(self._unlink_image, vm)
        self._reached("removal")
        await self._api(vm, "PATCH", "/vm", {"state": "Resumed"})
        return self._save(replace(vm, phase="ready"))

    async def _connect(self, vm: _Vm) -> base.ByteStream:
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                path = self._jail(vm) / "v.sock"
                reader, writer = await asyncio.open_unix_connection(path)
                writer.write(b"CONNECT 52\n")
                if (await reader.readline()).startswith(b"OK"):
                    return reader, writer
                writer.close()
        except OSError as error:
            raise base.RuntimeUnavailable(f"vsock: {error!r}") from error
        raise base.RuntimeUnavailable("the guest agent is not listening")

    async def _wait_ready(self, vm: _Vm) -> _Vm:
        deadline = time.monotonic() + BOOT_SECONDS
        while self._alive(vm):
            with suppress(base.RuntimeUnavailable):
                connection = await self._connect(vm)
                try:
                    await wire.stats(connection)
                    return self._save(replace(vm, phase="ready"))
                finally:
                    connection[1].close()
            if time.monotonic() > deadline:
                raise base.RuntimeUnavailable(f"{vm.instance_id} did not answer")
            await asyncio.sleep(0.002)
        return vm

    @_declared
    async def ensure_instance(self, spec: base.InstanceSpec) -> base.InstanceStatus:
        vm = self._read(spec.instance_id)
        if vm is not None and vm.phase == "loading":
            await asyncio.to_thread(self._reclaim, vm)
            vm = None
        vm = vm or await self._start(spec)
        if vm.phase == "paused" and self._alive(vm):
            vm = await self._resume(vm)
        if vm.phase == "booting":
            vm = await self._wait_ready(vm)
        return self._status(vm)

    def _status(self, vm: _Vm) -> base.InstanceStatus:
        alive = self._alive(vm)
        reason = None if alive else self._exit_reason(vm)
        saved = vm.phase == "suspended" and (self.images / vm.machine_id).exists()
        phase = PHASES[vm.phase] if alive and not saved else "exited"
        begun = datetime.fromisoformat(vm.started_at)
        return base.InstanceStatus(
            vm.instance_id, vm.machine_id, phase, reason, begun
        )

    def _exit_reason(self, vm: _Vm) -> Literal["oom", "exited"]:
        with suppress(FileNotFoundError):
            events = (self._group(vm) / "memory.events").read_text().split()
            if self._owns(vm) and int(events[events.index("oom_kill") + 1]):
                return "oom"
        return "exited"

    async def _inside(self, vm, argv, user, seconds) -> None:
        spec = base.ExecSpec(argv, "/", {}, None, user, seconds)
        await (await self._exec(vm, spec)).wait()

    async def _flush(self, vm: _Vm, grace_seconds: int = 0) -> None:
        with suppress(base.RuntimeUnavailable, TimeoutError):
            async with asyncio.timeout(grace_seconds + FLUSH_SECONDS):
                if grace_seconds:
                    for user in ("agent", "desktop"):
                        kill = [*base.SHELL, "kill -TERM -1"]
                        await self._inside(vm, kill, user, 1)
                    wait = [*base.SHELL, SETTLE]
                    await self._inside(vm, wait, "init", grace_seconds)
                await self._inside(vm, ["sync"], "init", FLUSH_SECONDS)

    @_declared
    async def destroy_instance(self, instance_id: str, grace_seconds: int = 0) -> None:
        vm = self._read(instance_id)
        if vm is None:
            return
        if vm.phase == "ready" and self._alive(vm):
            await self._flush(vm, grace_seconds)
        await asyncio.to_thread(self._reclaim, vm)

    def _release(self, vm: _Vm) -> None:
        group = self._group(vm)
        deadline = time.monotonic() + FLUSH_SECONDS
        while group.exists():
            with suppress(OSError):
                for pid in (group / "cgroup.procs").read_text().split():
                    os.kill(int(pid), signal.SIGKILL)
                group.rmdir()
            if time.monotonic() > deadline:
                raise base.RuntimeUnavailable(f"{vm.instance_id} is still there")
            time.sleep(0.001)
        if Path(f"/var/run/netns/hostbox-{vm.uid}").exists():
            _run("ip", "netns", "delete", f"hostbox-{vm.uid}")
        uid_claims.release(vm.uid)

    def _reclaim(self, vm: _Vm) -> None:
        if self._owns(vm):
            self._release(vm)
        shutil.rmtree(self._jail(vm), ignore_errors=True)
        self._unlock(vm.machine_id)
        self._record(vm.instance_id).unlink(missing_ok=True)
        self._jail(vm).parent.rmdir()

    @_declared
    async def list_instances(self) -> list[base.InstanceStatus]:
        return [self._status(vm) for vm in self._vms()]

    def _keep_image(self, vm: _Vm) -> None:
        temporary = self.images / f".{vm.machine_id}"
        shutil.rmtree(temporary, ignore_errors=True)
        temporary.mkdir()
        for name in ("state", "mem"):
            os.rename(self._jail(vm) / name, temporary / name)
        (temporary / "run").write_text(vm.run)
        _sync(temporary)
        temporary.rename(self.images / vm.machine_id)
        _sync(self.images)

    @_declared
    async def suspend_instance(self, instance_id: str) -> None:
        vm = self._read(instance_id)
        if vm is None or (self.images / vm.machine_id).exists():
            return
        if not self._alive(vm):
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        if vm.phase == "ready":
            await self._flush(vm)
        vm = self._save(replace(vm, phase="suspended"))
        (self._group(vm) / "memory.max").write_text("max")
        await self._api(vm, "PATCH", "/vm", {"state": "Paused"})
        await self._api(vm, "PUT", "/snapshot/create", SNAPSHOT)
        await asyncio.to_thread(self._keep_image, vm)

    @_declared
    async def remove_image(self, machine_id: str) -> None:
        await asyncio.to_thread(self._drop_image, machine_id)

    @_declared
    async def list_images(self) -> list[base.ImageInfo]:
        found = []
        for image in _listed(self.images, "[!.]*"):
            with suppress(FileNotFoundError):
                size = sum(file.stat().st_size for file in image.iterdir())
                run = (image / "run").read_text()
                found.append(base.ImageInfo(image.name, run, size))
        return found

    def _ready(self, instance_id: str) -> _Vm:
        vm = self._read(instance_id)
        if vm is None or vm.phase != "ready" or not self._alive(vm):
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        return vm

    async def _exec(self, vm: _Vm, spec: base.ExecSpec) -> _Exec:
        token = spec.env.get(base.EXEC_TOKEN, uuid4().hex)
        machine = vm.env if spec.user != "init" else {}
        env = {"HOME": HOMES[spec.user]} | machine | spec.env | {base.EXEC_TOKEN: token}
        reader, writer = await self._connect(vm)
        request = {
            "argv": spec.argv, "cwd": spec.cwd, "env": env, "user": spec.user,
            "timeout_seconds": spec.timeout_seconds,
        }  # fmt: skip
        writer.write(wire.frame(wire.EXEC, json.dumps(request).encode()))
        stdin = spec.stdin or b""
        for start in range(0, len(stdin), wire.MAX_PAYLOAD):
            chunk = stdin[start : start + wire.MAX_PAYLOAD]
            writer.write(wire.frame(wire.STDIN, chunk))
        writer.write(wire.frame(wire.STDIN))
        return _Exec(reader, writer, spec.timeout_seconds)

    async def exec(self, instance_id: str, spec: base.ExecSpec) -> _Exec:
        return await self._exec(self._ready(instance_id), spec)

    async def open_stream(
        self, instance_id: str, target: base.StreamTarget
    ) -> base.ByteStream:
        connection = await self._connect(self._ready(instance_id))
        try:
            return await wire.open_stream(connection, target)
        except base.RuntimeUnavailable:
            connection[1].close()
            raise

    async def stats(self, instance_id: str) -> base.Stats:
        vm = self._ready(instance_id)
        connection = await self._connect(vm)
        try:
            stats = await wire.stats(connection)
            return replace(stats, mem_limit_bytes=vm.mem_mib * 2**20)
        finally:
            connection[1].close()

    @_declared
    async def list_foreign(self) -> list[base.ForeignInfo]:
        found = []
        for other in self._foreign():
            install = other.name
            for kind, folder, pattern in (
                ("disk", "disks", "*.ext4"),
                ("image", "images", "[!.]*"),
                ("instance", "instances", "*.json"),
                ("snapshot", "snapshots", "*.ext4"),
            ):
                for path in _listed(other / folder, pattern):
                    found.append(base.ForeignInfo(kind, path.stem, install))
        return found
