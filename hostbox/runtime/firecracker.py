"""Manage jailed microVMs, guest disks and suspend images."""

import asyncio
import ctypes
import errno
import fcntl
import fnmatch
import functools
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_hex
from stat import S_ISREG, S_ISSOCK
from typing import Any, Literal, NoReturn
from uuid import uuid4

import httpx

from hostbox import durable
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.egress import authority
from hostbox.egress import docker as egress
from hostbox.runtime import agent_client as wire
from hostbox.runtime import base, huge_pages, uid_claims, userfault
from hostbox.runtime import microvm_net as net
from hostbox.runtime.held_output import HeldOutput

BOOT_ARGS = Path(__file__).with_name("boot-args")
SLICE = Path("/sys/fs/cgroup/hostbox.slice")
PROC = Path("/proc")
NETNS = Path("/var/run/netns")
VMM_MEM_MIB, PIDS_MAX, OVERHEAD_MIB, MIN_MEM_MIB = 64, 64, 12, 256
GUEST_UID, BOOT_SECONDS, FLUSH_SECONDS, SNAPSHOT_SECONDS = 1000, 30, 5, 300
CONNECT_SECONDS, RESTART_SECONDS = 5, 1
CLOCK_TRIES, CLOCK_SECONDS, RESEED_TRIES = 3, 2, 3
OLD_AGENT = "the guest agent predates the clock frame, so the clock stays as it was"
OLD_SEED = "the guest agent predates the reseed frame: it keeps its image's random pool"
CPU_PERIOD_USEC, CPU_WEIGHT, VMM_NOFILE = 100_000, 100, 1024
VOLUME_NAME = 1024 + 120  # s_volume_name, 16 bytes, in the ext4 superblock
DRIVE_BYTES_PER_SECOND, DRIVE_OPS_PER_SECOND = 50 * 2**20, 2000
PHASES: dict[str, Literal["starting", "ready", "exited"]] = {
    "booting": "starting",
    "loading": "starting",
    "paused": "starting",
    "owned": "starting",
    "ready": "ready",
    "suspended": "starting",
}
WRITE_BUNDLE = (
    "mkdir -p /run/hostbox && "
    f"{{ cat /etc/ssl/certs/ca-certificates.crt 2>/dev/null; cat; }} > {base.BUNDLE}"
)
SETTLE = "while stat -c %u /proc/[0-9]* 2>&- | grep -qxE '100[02]'; do sleep 0.05; done"
LOAD = {
    "snapshot_path": "state",
    "mem_backend": {"backend_type": "File", "backend_path": "mem"},
    "resume_vm": False,
}
FILLED = LOAD | {"mem_backend": {"backend_type": "Uffd", "backend_path": "uffd"}}
SNAPSHOT = {"snapshot_type": "Full", "snapshot_path": "state", "mem_file_path": "mem"}
# Never inflated: it hands the host back the free 2 MiB blocks the guest reports.
BALLOON = {"amount_mib": 0, "deflate_on_oom": False, "free_page_reporting": True}
COPY = ("cp", "--reflink=auto", "--sparse=auto")
OWNED_CHUNK = 8 * 2**20
PLACEHOLDER = re.compile(r"hostboxsec_[0-9a-f]{32}")
READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
PUNCH_HOLE = 0x01 | 0x02  # FALLOC_FL_KEEP_SIZE | FALLOC_FL_PUNCH_HOLE
# O_PATH is Linux's, where a microVM runs. Elsewhere no socket opens, and none is there.
NODE = getattr(os, "O_PATH", os.O_NONBLOCK) | os.O_NOFOLLOW | os.O_CLOEXEC


def disks_of(root: Path, install_id: str) -> Path:
    return root / "installs" / install_id / "disks"


def found(name: str) -> str | None:
    """hostbox's own folder first: the installer puts Firecracker beside it."""
    path = os.environ.get("PATH", os.defpath)
    return shutil.which(name, path=f"{Path(sys.executable).parent}{os.pathsep}{path}")


def rate_limiter() -> dict[str, dict[str, int]]:
    return {
        "bandwidth": {"size": DRIVE_BYTES_PER_SECOND, "refill_time": 1000},
        "ops": {"size": DRIVE_OPS_PER_SECOND, "refill_time": 1000},
    }


def vm_config(spec: base.InstanceSpec, boot_args: str) -> dict[str, Any]:
    device = {"iface_id": "eth0", "host_dev_name": net.TAP}
    wired = isinstance(spec.network, base.ProxyOnly)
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
        "machine-config": {
            "vcpu_count": spec.vcpus,
            "mem_size_mib": spec.mem_mib,
            **huge_pages.asked(spec.mem_mib),
        },  # fmt: skip
        "vsock": {"guest_cid": 3, "uds_path": "v.sock"},
        "balloon": BALLOON,
    } | ({"network-interfaces": [device]} if wired else {})


def jailer_args(
    jailer: str, firecracker: str, base_dir: str, uid: int, mem_mib: int, vcpus: int,
    fsize: int, *vmm_args: str,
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
        "--resource-limit", f"fsize={fsize}",
        "--new-pid-ns",
        "--netns", f"/var/run/netns/hostbox-{uid}",
        "--daemonize",
        "--",
        "--api-sock", "fc.sock",
        *vmm_args,
    ]  # fmt: skip


def _image_files(run: str, net: int | None, secrets: dict) -> dict[str, bytes | None]:
    """What an older release wrote, and reads to resume after a rollback."""
    return {
        "run": run.encode(),
        "net": None if net is None else str(net).encode(),
        "secrets": json.dumps(secrets).encode() if secrets else None,
    }


class _Refused(base.RuntimeUnavailable):
    """Firecracker answered and said no: the same request would fail again."""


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


def _labels(path: Path) -> tuple[bool, int, int] | None:
    """The image's labels as `hostbox template export` names the ext4 volume:
    `hostbox:<min_mem_mib>`, then `:d` for a desktop, then `:<vcpus>` when it asks
    for more than one. A malformed name is not a template, as a malformed label is
    not on Docker."""
    with path.open("rb") as file:
        file.seek(VOLUME_NAME)
        name = file.read(16).rstrip(b"\0").decode("ascii", "replace")
    if not name.startswith("hostbox:"):
        return False, MIN_MEM_MIB, 1
    mem, *rest = name.removeprefix("hostbox:").split(":")
    desktop = rest[:1] == ["d"]
    vcpus, *extra = rest[desktop:] or ["1"]
    if extra or not (mem.isdecimal() and vcpus.isdecimal()):
        return None
    if int(mem) >= MIN_MEM_MIB and int(vcpus) >= 1:
        return desktop, int(mem), int(vcpus)
    return None


def _hosts(root: Path) -> tuple[str, ...] | None:
    """The hosts of the image's label, which the build writes beside the root, so the
    host reads them without mounting it. A root with no such file has none, as one
    built before the file was; a file that is not such a list is not a template."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        descriptor = os.open(root.with_suffix(".hosts"), flags)
    except FileNotFoundError:
        return ()
    except OSError:
        return None
    with os.fdopen(descriptor, "rb") as file:
        regular = S_ISREG(os.fstat(descriptor).st_mode)
        said = file.read(egress.HOSTS_MOST + 1) if regular else b""
    return egress.listed(said) if regular and len(said) <= egress.HOSTS_MOST else None


def _open_file(
    name: str, folder: int, refusal: Exception, single: bool, flags: int = READ
) -> int:
    """Never through a symlink. A single file has no other name to change it by."""
    try:
        descriptor = os.open(name, flags, dir_fd=folder)
    except OSError as error:
        if error.errno not in (errno.ELOOP, errno.ENOENT):
            raise
        raise refusal from error
    found = os.fstat(descriptor)
    if not S_ISREG(found.st_mode) or (single and found.st_nlink != 1):
        os.close(descriptor)
        raise refusal
    return descriptor


def _give(
    source: Path, jail: int, name: str, uid: int, refusal: Exception, single: bool
) -> int:
    """Links source into a jail that only hostboxd writes yet, and returns its size."""
    folder = os.open(source.parent, FOLDER)
    try:
        descriptor = _open_file(source.name, folder, refusal, single)
        try:
            os.link(
                source.name, name, src_dir_fd=folder, dst_dir_fd=jail,
                follow_symlinks=False,
            )  # fmt: skip
            found = os.fstat(descriptor)
            if os.stat(name, dir_fd=jail, follow_symlinks=False).st_ino != found.st_ino:
                raise refusal
            os.fchown(descriptor, uid, uid)
            return found.st_size
        finally:
            os.close(descriptor)
    finally:
        os.close(folder)


def _punch(descriptor: int, at: int, length: int) -> None:
    fallocate = getattr(durable.LIBC, "fallocate", None)
    if fallocate is None:
        raise OSError(errno.EOPNOTSUPP, "no fallocate here")
    fallocate.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int64, ctypes.c_int64]
    if fallocate(descriptor, PUNCH_HOLE, at, length):
        raise OSError(ctypes.get_errno(), f"a hole at {at:#x} was not punched")


def _sparse(descriptor: int) -> int:
    """Punches out each run of the file's blocks that hold only zeros, and returns the
    bytes it punched. A hole reads as the zeros it replaced, so a pass cut anywhere
    leaves every byte as it was, and another pass punches what it did not reach."""
    found = os.fstat(descriptor)
    block, punched, run, at = found.st_blksize, 0, None, 0
    held, zero = bytearray(OWNED_CHUNK // block * block), bytes(block)
    while at < found.st_size:
        if not (got := os.preadv(descriptor, [held], at)):
            break
        for k in range(0, got, block):
            if held.startswith(zero if got - k >= block else zero[: got - k], k):
                run = at + k if run is None else run
            elif run is not None:
                _punch(descriptor, run, at + k - run)
                punched, run = punched + at + k - run, None
        at += got
    if run is not None:
        _punch(descriptor, run, at - run)
        punched += at - run
    return punched


def _guest_spans(maps: str, size: int) -> list[tuple[int, int, int]]:
    """The VMM's mappings of the memory file a snapshot was loaded from: the mappings
    of one file that add up to the guest's memory, each with its offset in the file."""
    files: dict[tuple[str, str], list[tuple[int, int, int]]] = {}
    for line in maps.splitlines():
        span, _, offset, device, inode, *_ = line.split()
        if inode != "0":
            low, high = (int(end, 16) for end in span.split("-"))
            files.setdefault((device, inode), []).append((low, high, int(offset, 16)))
    for spans in files.values():
        if sum(high - low for low, high, _ in spans) == size:
            return spans
    return []


def _holes(image: Path, offset: int, length: int) -> list[tuple[int, int]]:
    """The holes of the image in `length` bytes from `offset`, from that offset. With
    none found each page is read and written back."""
    found, at = [], 0
    with suppress(OSError):
        descriptor = os.open(image, READ)
        try:
            while at < length:
                hole = os.lseek(descriptor, offset + at, os.SEEK_HOLE) - offset
                if hole >= length:
                    break
                try:
                    at = os.lseek(descriptor, offset + hole, os.SEEK_DATA) - offset
                except OSError as why:  # ENXIO: no data after the hole
                    if why.errno != errno.ENXIO:
                        break  # where this hole ends is unknown: read it
                    at = length
                found.append((hole, at := min(at, length)))
        finally:
            os.close(descriptor)
    return found


HELD_FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC


def _proc_text(process: int, name: str) -> str:
    """A file of the process `process`, a held descriptor of its /proc folder: a
    held folder never names another process, though its number may be used again."""
    descriptor = os.open(name, os.O_RDONLY | os.O_CLOEXEC, dir_fd=process)
    with open(descriptor, encoding="utf-8", errors="replace") as text:
        return text.read()


def _owned(process: int, spans: list[tuple[int, int, int]], image: Path | None = None,
           fresh: set[int] | None = None) -> None:  # fmt: skip
    """Give the paused VMM private pages before the guest can modify them.

    For a file-backed mapping, write each page back to itself, substituting zeros
    for holes to avoid filling the page cache. With a fresh mapping, copy only the
    image data and preserve the pages the loader already populated.
    """
    descriptor = os.open("mem", os.O_RDWR | os.O_CLOEXEC, dir_fd=process)
    source = descriptor
    try:
        if fresh is not None and image is not None:
            source = os.open(image, READ)
        held = memoryview(bytearray(OWNED_CHUNK))
        zeros = memoryview(bytes(OWNED_CHUNK))
        for low, high, offset in spans:
            holes = _holes(image, offset, high - low) if image else []
            at, shift = low, 0 if source == descriptor else offset - low
            for hole, end in [*holes, (high - low, high - low)]:
                for a, b in _around(fresh or set(), at, low + hole):
                    _written_back(descriptor, held, a, b, source, shift)
                if source == descriptor:
                    _written_back(descriptor, zeros, low + hole, low + end, source)
                at = low + end
    finally:
        os.close(descriptor)
        if source != descriptor:
            os.close(source)


def _around(pages: set[int], low: int, high: int) -> list[tuple[int, int]]:
    """The runs from `low` to `high` that hold none of the pages."""
    runs = []
    for page in sorted(p for p in pages if low - userfault.PAGE < p < high):
        if page > low:
            runs.append((low, page))
        low = max(low, page + userfault.PAGE)
    return [*runs, (low, high)] if low < high else runs


def _written_back(descriptor: int, held: memoryview, at: int, high: int, source: int,
                  shift: int = 0) -> None:  # fmt: skip
    """Each page from `at` to `high` read from `source`, `shift` bytes on, into `held`
    and written, or with `held` read-only, its zeros written."""
    while at < high:
        chunk = held[: min(OWNED_CHUNK, high - at)]
        if not held.readonly:
            chunk = chunk[: os.preadv(source, [chunk], at + shift)]
            if not chunk:
                raise OSError(f"no bytes at {at:#x}")
        done = 0
        while done < len(chunk):
            if not (wrote := os.pwrite(descriptor, chunk[done:], at + done)):
                raise OSError(f"no bytes written at {at + done:#x}")
            done += wrote
        at += len(chunk)


def _held_socket(jail: Path, name: str, uid: int) -> int:
    """The socket's own inode, checked: a connect to /proc/self/fd/N reaches that
    inode and looks up no name the VMM can change after the check."""
    folder = os.open(jail, FOLDER)
    try:
        held = os.open(name, NODE, dir_fd=folder)
    finally:
        os.close(folder)
    found = os.fstat(held)
    if not S_ISSOCK(found.st_mode) or found.st_uid != uid:
        os.close(held)
        raise base.RuntimeUnavailable(f"{name} is not the VMM's socket")
    return held


def _beside_jails(release: str, folder: Path) -> str:
    """The jailer copies its exec file into each jail with `copy_file_range`, which
    XFS makes a reflink only from a file on the same filesystem: kept there, the copy
    is not written again for every machine that outlives writeback. Where the copy
    cannot be made, as on a full pool, the release's own file is the exec file, and
    a copy that is not the release's is never run."""
    kept, wanted = folder / "firecracker", Path(release).read_bytes()
    with suppress(OSError), os.fdopen(os.open(kept, READ), "rb") as file:
        if os.fstat(file.fileno()).st_mode & 0o7777 == 0o755 and file.read() == wanted:
            return str(kept)
    new = folder / ".firecracker.new"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        with os.fdopen(os.open(new, flags, 0o700), "wb") as file:
            file.write(wanted)
            os.fchmod(file.fileno(), 0o755)
            file.flush()
            os.fsync(file.fileno())
        new.replace(kept)
    except OSError as why:
        logging.warning("no copy of firecracker beside the jails: %s", why)
        for left in (new, kept):
            with suppress(OSError):
                left.unlink()
        return release
    return str(kept)


def _run(*argv: object) -> None:
    try:
        done = subprocess.run(
            [str(word) for word in argv],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )  # fmt: skip
    except OSError as error:
        why = f"{Path(str(argv[0])).name}: {error.strerror}"
        raise base.RuntimeUnavailable(why) from error
    if done.returncode:
        lines = (line.strip() for line in reversed(done.stderr.splitlines()))
        tail = next(filter(None, lines), "")
        raise base.RuntimeUnavailable(f"{argv[0]}: {tail[-300:]}")


def _name(name: str, record: Path | None = None) -> None:
    # Recorded only once the add ended well: a mount a failed or interrupted add may
    # have left is not known to be hostbox's, and stays until a reboot.
    first = record is not None and net.netns_unmounted()
    _run(*net.on_host(["ip", "netns", "add", name]))
    if first:
        net.made_netns_mount(record)
    if step := net.recovered(NETNS, name):
        _run(*step)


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
    net: int | None = None
    hosts: tuple[str, ...] = ()
    secrets: dict[str, str] = field(default_factory=dict)
    lacks: tuple[str, ...] = ()
    root: str = ""


_SHAPE: dict[str, Any] = {
    "instance_id": str, "machine_id": str, "uid": int, "run": str, "env": dict,
    "started_at": str, "phase": str, "mem_mib": int, "net": (int, type(None)),
    "hosts": (list, tuple), "secrets": dict, "lacks": (list, tuple),
    "root": str,
}  # fmt: skip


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
    """Manage one Firecracker process per running guest and its host resources."""

    kind = "firecracker"
    templates_in_data = True

    def __init__(
        self,
        install_id: str,
        root: Path,
        jailer: str = "jailer",
        firecracker: str = "firecracker",
        allowed: Callable[[], dict[str, list[str]]] | None = None,
        grant: Callable[[str], dict | None] = lambda name: None,
        authority: Path | None = None,
        uids: uid_claims.UidBlock | None = None,
    ) -> None:
        """`allowed` reads each machine's hosts as the store holds them. With none, a
        running guest's hosts cannot change. `grant` reads a secret as the proxy
        takes it, and `authority` is the file that keeps the install's authority."""
        self.install_id, self.root, self.allowed = install_id, root, allowed
        self.grant, self.authority = grant, authority
        self.uids = uids or uid_claims.configured({})
        self.ca: dict[str, str] | None = None
        self.proxy: subprocess.Popen | None = None
        self.sent: tuple[int, dict] | None = None
        self.nat_wanted: str | None = None
        self.control = uid_claims.CLAIMS.parent / f"egress-{install_id}.sock"
        self.owner = str((root / "installs" / install_id).resolve())
        self.egress_owner, self.proxy_uid = f"{self.owner}/egress", None
        self.jailer, self.firecracker = found(jailer), found(firecracker)
        if self.jailer is None or self.firecracker is None:
            raise base.RuntimeUnavailable(
                "jailer and firecracker must be beside hostbox or on PATH"
            )
        self.boot_args = BOOT_ARGS.read_text().strip()
        self.filled = userfault.DEVICE.exists()
        self.installs, self.templates = root / "installs", root / "templates"
        self.jails = root / "jail"
        self.disks = disks_of(root, install_id)
        self.images = self.installs / install_id / "images"
        self.snapshots = self.installs / install_id / "snapshots"
        self.records = self.installs / install_id / "instances"
        self.agents = self.installs / install_id / "agents"
        self.blanks, self.netns_record = root / "blank", root / net.NETNS_RECORD
        self.locks: dict[str, int] = {}
        # A new hostboxd cannot know which sets failed, so its first tick tries each.
        self.unclocked = {vm.instance_id for vm in self._vms() if vm.phase == "ready"}
        self.wiring, self.claiming = threading.Lock(), threading.Lock()
        for folder in (
            self.disks, self.images, self.snapshots, self.records, self.blanks,
            self.agents,
        ):  # fmt: skip
            folder.mkdir(parents=True, exist_ok=True)
        self.firecracker = _beside_jails(self.firecracker, self.installs / install_id)
        # The frames each guest's agent closed on, by instance, as `GET /v1/pool` says.
        self.old_agents: dict[str, tuple[str, ...]] = {}
        for vm in map(self._rooted, self._vms()):
            if lacks := {*vm.lacks, *self._found(vm)}:
                self._lacks(vm, *lacks)
        (self.jails / "firecracker").mkdir(parents=True, exist_ok=True)
        names = [f"hostbox-{vm.uid}" for vm in self._vms()]
        for name in (net.proxy_netns(install_id), *names):
            if step := net.recovered(NETNS, name):
                net.attempt(step)
        alive = []
        for vm in self._vms():
            uid_claims.claim(vm.uid, self.owner)
            if self._alive(vm):
                alive.append(vm.machine_id)
        for left in _listed(self.records, ".*.tmp"):  # a write a power loss cut
            left.unlink(missing_ok=True)
        self._adopt_jails()
        for machine in alive + list(self._held_machines().values()):
            with suppress(base.DiskBusy, FileNotFoundError):
                self._lock(machine)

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

    def _named(self, uid: int) -> Path:
        """Names the machine a uid's jail holds, so a leftover with no record can
        still let its disk go."""
        return self.jails / "firecracker" / str(uid) / "machine"

    def _wired(self, uid: int) -> Path:
        """Names the network index a uid's jail holds, so a leftover with no record
        keeps its addresses until its network is swept."""
        return self.jails / "firecracker" / str(uid) / "net"

    def _held_machines(self) -> dict[int, str]:
        found = {}
        for folder in _listed(self.jails / "firecracker", "[0-9]*"):
            with suppress(FileNotFoundError, ValueError):
                if self._holds(uid := int(folder.name)):
                    found[uid] = self._named(uid).read_text()
        return found

    def huge_pages(self) -> tuple[str | None, dict[str, tuple[int, int]]]:
        """The host's mode, and each running microVM's guest memory on huge pages
        and resident, read from its VMM's smaps, which only root may."""
        backed = {}
        for vm in (vm for vm in self._vms() if vm.phase == "ready"):
            with suppress(OSError):
                listed = self._group(vm) / "cgroup.procs"
                procs = listed.read_text().split() if self._owns(vm) else []
                smaps = [(PROC / pid / "smaps").read_text() for pid in procs]
                found = [huge_pages.guest_backing(m, vm.mem_mib) for m in smaps]
                # A uid released during the read may be another install's by now, and
                # a pid another process's: only a sample nothing changed under counts.
                same = self._owns(vm) and listed.read_text().split() == procs
                again = self._read(vm.instance_id)
                if found and same and again and again.uid == vm.uid:
                    backed[vm.instance_id] = max(found, key=lambda f: f[1])
        return huge_pages.setting(), backed

    def _group(self, vm: _Vm) -> Path:
        return SLICE / str(vm.uid)

    def _record(self, instance_id: str) -> Path:
        return self.records / f"{instance_id}.json"

    def _read(self, instance_id: str) -> _Vm | None:
        """A record that cannot be read is gone, and its instance with it: the uid
        it named is then a stray, found by its claim and its jail."""
        path = self._record(instance_id)
        try:
            found = json.loads(path.read_bytes())
            # A field this release does not know came from a newer one: a rollback
            # reads the record without it, and never ends a guest over it.
            vm = _Vm(**{k: v for k, v in dict(found).items() if k in _SHAPE})
            for name, shape in _SHAPE.items():
                value = getattr(vm, name)
                if not isinstance(value, shape) or isinstance(value, bool):
                    raise ValueError(f"{name} is a {type(value).__name__}")
            datetime.fromisoformat(vm.started_at)
            if vm.instance_id != instance_id:
                raise ValueError("it names another instance")
            return vm
        except FileNotFoundError:
            return None
        except (ValueError, TypeError) as error:
            durable.unreadable(path, error)
            return None

    def _vms(self) -> list[_Vm]:
        found = [self._read(path.stem) for path in _listed(self.records, "*.json")]
        return [vm for vm in found if vm is not None]

    def _save(self, vm: _Vm) -> _Vm:
        durable.write(self._record(vm.instance_id), json.dumps(asdict(vm)).encode())
        return vm

    async def _saved(self, vm: _Vm) -> _Vm:
        """The record is on disk before the step that relies on it, and its syncs
        hold a thread, never the event loop."""
        return await asyncio.to_thread(self._save, vm)

    def _adopt_jails(self) -> None:
        """A reboot empties /run, so a jail whose record was lost has no claim. Its
        `data` is a link to one of this install's disks, whatever the files in it
        say, so its uid is claimed again and the jail is swept as a stray."""
        disks = {(s.st_dev, s.st_ino): p.stem for p, s in _sized(self.disks, "*.ext4")}
        for folder in _listed(self.jails / "firecracker", "[0-9]*"):
            with suppress(OSError, ValueError):
                data = (folder / "root" / "data").lstat()
                machine = disks.get((data.st_dev, data.st_ino))
                if machine and uid_claims.claim(uid := int(folder.name), self.owner):
                    durable.write(self._named(uid), machine.encode())

    def _owns(self, vm: _Vm) -> bool:
        return self._holds(vm.uid)

    def _holds(self, uid: int) -> bool:
        with suppress(FileNotFoundError):
            return os.readlink(uid_claims.CLAIMS / str(uid)) == self.owner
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
        except BaseException as error:
            try:
                os.close(descriptor)
            except OSError as close_error:
                error.add_note(f"Closing the disk also failed: {close_error!r}")
            if isinstance(error, BlockingIOError):
                raise base.DiskBusy(machine_id) from error
            raise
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
        found = []
        for path, stat in files:
            id, hexdigest = path.stem.rsplit("-", 1)
            with suppress(FileNotFoundError):
                labels, hosts = _labels(path), _hosts(path)
                if labels and hosts is not None:
                    found.append(Template(
                        id=id, version=hexdigest[:12], digest=f"sha256:{hexdigest}",
                        desktop=labels[0], min_mem_mib=labels[1], vcpus=labels[2],
                        egress_hosts=hosts, bytes=stat.st_blocks * 512,
                    ))  # fmt: skip
        return found

    @_declared
    async def remove_template(self, template_id: str, digest: str) -> int:
        if template_id == "base":
            raise ValueError("base is removed only by an upgrade")
        with suppress(FileNotFoundError):
            found = (path := self._root(template_id, digest)).stat()
            path.unlink()
            path.with_suffix(".hosts").unlink(missing_ok=True)
            await asyncio.to_thread(durable.sync, self.templates)
            return found.st_blocks * 512 if found.st_nlink == 1 else 0
        return 0

    def _root(self, template_id: str, digest: str) -> Path:
        return self.templates / f"{template_id}-{digest.removeprefix('sha256:')}.ext4"

    def _rootfs(self, template_id: str, digest: str) -> Path:
        if (path := self._root(template_id, digest)).is_file():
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
            durable.sync(temporary)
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
        durable.sync(temporary)
        temporary.rename(disk)
        durable.sync(self.disks)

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
        if machine_id in self.locks or any(
            vm.machine_id == machine_id for vm in self._vms()
        ):
            raise base.DiskBusy(machine_id)
        self._disk(machine_id).unlink(missing_ok=True)
        self._disk(machine_id).with_suffix(".tmp").unlink(missing_ok=True)
        (self.agents / f"{machine_id}.json").unlink(missing_ok=True)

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
            durable.sync(temporary)
            temporary.rename(path)
        finally:
            temporary.unlink(missing_ok=True)
        durable.sync(self.snapshots)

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

    def _fill(self, vm: _Vm, spec: base.InstanceSpec, into: int) -> int:
        jail, missing = self._jail(vm), base.ImageMissing(vm.machine_id)
        os.link(self._kernel(), jail / "vmlinux")
        os.link(self._rootfs(spec.template_id, spec.template_digest), jail / "rootfs")
        disk = base.RuntimeUnavailable(f"{vm.machine_id}: the disk is not a file")
        disk_bytes = _give(self._disk(vm.machine_id), into, "data", vm.uid, disk, False)
        if spec.restore:
            for name in ("state", "mem"):
                image = self.images / vm.machine_id / name
                _give(image, into, name, vm.uid, missing, True)
            return disk_bytes
        boot = self.boot_args
        if vm.net is not None:
            boot = f"{boot} {net.boot_arg(vm.net)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        with os.fdopen(os.open("vm.json", flags, 0o600, dir_fd=into), "w") as file:
            os.fchown(file.fileno(), vm.uid, vm.uid)
            file.write(json.dumps(vm_config(spec, boot)))
        return disk_bytes

    def _launch(self, vm: _Vm, spec: base.InstanceSpec) -> None:
        base.step("jail")
        if (self.filled or not spec.restore) and huge_pages.asked(spec.mem_mib):
            huge_pages.make_room(spec.mem_mib)
        self._jail(vm).mkdir()
        into = os.open(self._jail(vm), FOLDER)
        try:
            disk_bytes = self._fill(vm, spec, into)
        finally:
            os.close(into)
        fsize = max(disk_bytes, spec.mem_mib * 2**20)
        vmm_args = () if spec.restore else ("--config-file", "vm.json")
        _name(f"hostbox-{vm.uid}", self.netns_record)
        if vm.net is not None:
            base.step("network")
            self._join(vm)
        base.step("jailer")
        _run(*jailer_args(
            self.jailer, self.firecracker, str(self.jails), vm.uid, spec.mem_mib,
            spec.vcpus, fsize, *vmm_args,
        ))  # fmt: skip
        self._first_to_die(vm)

    def _first_to_die(self, vm: _Vm) -> None:
        """Every process in the microVM's cgroup gets the adjustment, read back
        until two reads in a row find none without it: the jailer's last fork may
        land after the first read. A pid that is gone has nothing left to adjust."""
        want, clean = str(base.GUEST_OOM_SCORE_ADJ), 0
        for _ in range(100):
            try:
                pids = (self._group(vm) / "cgroup.procs").read_text().split()
            except FileNotFoundError:
                return
            clean += 1
            for pid in pids:
                with suppress(FileNotFoundError, ProcessLookupError):
                    score = PROC / pid / "oom_score_adj"
                    if score.read_text().strip() != want:
                        score.write_text(want)
                        clean = 0
            if clean == 2:
                return
            time.sleep(0.005)

    def _join(self, vm: _Vm) -> None:
        with self.wiring:
            if not net.ready(self.install_id):
                self._drop_proxy()
                link = net.out_link(self.install_id)
                if (net.HOST_LINKS / link).exists():
                    raise base.RuntimeUnavailable(f"{link} is another install's link")
                _name(net.proxy_netns(self.install_id), self.netns_record)
                for step in net.made_proxy(
                    self.install_id, net.route_out(net.host_addresses())
                ):
                    net.run(step)
                net.load_table(self.install_id, self._proxy_uid())
                net.run(["nft", "-f", "-"], net.nat(self.install_id))
                net.FORWARDING.write_text("1")
            net.open_forward(self.install_id)
            for step in net.joined(self.install_id, vm.uid, vm.net):
                net.run(step)
            self._mend()

    def _mend(self, leaving: int | None = None) -> None:
        """Under the wiring lock: while the proxy namespace holds a machine's end, the
        proxy runs in it and holds the policy for every machine recorded but leaving.
        Starting the proxy puts back a forward rule lost while hostboxd was down."""
        if not (NETNS / net.proxy_netns(self.install_id)).exists():
            return
        if not net.members(self.install_id):
            return
        if self.proxy is None or self.proxy.poll() is not None:
            net.open_forward(self.install_id)
            self._start_proxy()
        allowed = self.allowed() if self.allowed else {}
        vms = [vm for vm in self._vms() if vm.net is not None and vm.uid != leaving]
        policy = {"policy": net.policy(vms, allowed, self.grant)}
        if any("secrets" in entry for entry in policy["policy"]):
            self._authority()
            policy |= {"authority": self.ca} if self.ca else {}
        if self.sent != (self.proxy.pid, policy):
            net.ask(self.control, policy)
            if self.proxy.poll() is None:
                self.sent = (self.proxy.pid, policy)

    def _authority(self) -> None:
        """The install's authority, made once with the openssl the proxy signs with."""
        if self.ca or self.authority is None:
            return
        self.ca = durable.read_json(self.authority)
        if self.ca is None:
            self.ca = authority.authority()
            durable.write(self.authority, json.dumps(self.ca).encode())

    def _mended(self) -> None:
        with self.wiring:
            self._mend()

    def _start_proxy(self) -> None:
        """The control socket is bound here, in a folder only root reaches, and the
        proxy is handed it, so nothing else on the host can send it a policy."""
        self._stop_proxy()
        self.control.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        uid = self._proxy_uid()
        net.load_table(self.install_id, uid)
        proxy = net.start_proxy(self.install_id, self.control, net.code(), uid)
        self.proxy, self.sent = proxy, None
        threading.Thread(target=self._supervise, args=(proxy,), daemon=True).start()

    def _proxy_uid(self) -> int:
        """A uid from the guests' range, claimed as a guest's is but for the proxy,
        so nothing else on the host runs as it. A restarted hostboxd finds it."""
        if self.proxy_uid is None:
            self.proxy_uid = self._proxy_claim() or self._claim_proxy_uid()
        return self.proxy_uid

    def _proxy_claim(self) -> int | None:
        for link in _listed(uid_claims.CLAIMS, "[0-9]*"):
            with suppress(OSError):
                if os.readlink(link) == self.egress_owner:
                    return int(link.name)
        return None

    def _claim_proxy_uid(self) -> int:
        uid_claims.CLAIMS.mkdir(parents=True, exist_ok=True)
        held = self._held_uids()
        for uid in self.uids.microvm_uids():
            jailed = (self.jails / "firecracker" / str(uid)).exists()
            if uid not in held and not jailed:
                if uid_claims.claim(uid, self.egress_owner):
                    return uid
        raise base.RuntimeUnavailable("no uid is free for the proxy")

    def _supervise(self, proxy: subprocess.Popen) -> None:
        proxy.wait()
        time.sleep(RESTART_SECONDS)
        with self.wiring, suppress(base.RuntimeUnavailable, OSError):
            if self.proxy is proxy:
                self._mend()

    def _stop_proxy(self) -> None:
        """Stops this run's proxy and anything else in the namespace, such as a proxy
        an earlier run of hostboxd left."""
        proxy, self.proxy, self.sent = self.proxy, None, None
        if proxy is not None:
            proxy.kill()
            proxy.wait()
        for pid in net.netns_pids(self.install_id):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)

    def _leave(self, uid: int) -> None:
        """A machine's end goes and the ends left are counted under one lock, so of
        two machines leaving at once exactly one sees none and takes the namespace."""
        proxy = net.proxy_netns(self.install_id)
        with self.wiring:
            if not (NETNS / proxy).exists():
                return
            net.attempt(["ip", "-n", proxy, "link", "delete", net.proxy_end(uid)])
            if not net.members(self.install_id):
                self._drop_proxy()
            else:
                self._mend(leaving=uid)

    def _strays(self) -> list[str]:
        """Uids this runtime holds that no record names, by jail or by namespace, and
        an idle proxy. A start claims its uid and writes its record under one lock."""
        proxy = net.proxy_netns(self.install_id)
        with self.claiming:
            named = [p.name for p in _listed(self.jails / "firecracker", "[0-9]*")]
            netns = _listed(NETNS, "hostbox-*")
            named += [p.name.removeprefix("hostbox-") for p in netns]
            recorded = {vm.uid for vm in self._vms()}
            uids = {int(n) for n in named if n.isdigit()} - recorded
            machines = [f"hostbox-{uid}" for uid in sorted(uids) if self._holds(uid)]
        held = (NETNS / proxy).exists()
        routed = held or net.owns(self.install_id)
        idle = False
        with suppress(base.RuntimeUnavailable):
            idle = routed and not (held and net.members(self.install_id))
        return machines + ([proxy] if idle else [])

    def _drop_stray(self, name: str) -> None:
        if name == net.proxy_netns(self.install_id):
            with self.wiring:
                if not (NETNS / name).exists() or not net.members(self.install_id):
                    self._drop_proxy()
        elif name in self._strays():
            uid = int(name.removeprefix("hostbox-"))
            machine = self._held_machines().get(uid)
            self._free(uid, name, True, machine)
            if machine is not None:
                self._unlock(machine)
            shutil.rmtree(self.jails / "firecracker" / str(uid), ignore_errors=True)

    def _drop_proxy(self) -> None:
        self._stop_proxy()
        if net.owns(self.install_id):
            nat = ["nft", "delete", "table", "ip", net.proxy_netns(self.install_id)]
            net.attempt(nat)
            net.close_forward(self.install_id)
            net.attempt(["ip", "link", "delete", net.out_link(self.install_id)])
        if (NETNS / net.proxy_netns(self.install_id)).exists():
            proxy = net.proxy_netns(self.install_id)
            net.run(net.on_host(["ip", "netns", "delete", proxy]))
        if (uid := self._proxy_claim()) is not None:
            uid_claims.release(uid)
        self.proxy_uid = None

    def _taken_nets(self, but: str | None = None) -> set[int | None]:
        """An image's `net` that cannot be read is skipped: a resume refuses it."""
        taken = {vm.net for vm in self._vms()}
        for folder in _listed(self.jails / "firecracker", "[0-9]*"):
            with suppress(FileNotFoundError, ValueError):
                if self._holds(uid := int(folder.name)):
                    taken.add(int(self._wired(uid).read_text()))
        for image in _listed(self.images, "*"):
            with suppress(FileNotFoundError, ValueError):
                if image.name != but:
                    taken.add(int((image / "net").read_text()))
        return taken

    def _free_net(self) -> int:
        taken = self._taken_nets()
        for index in net.GUESTS:
            if index not in taken:
                return index
        raise base.RuntimeUnavailable("every machine network is taken")

    def _held_uids(self) -> set[int]:
        """A disk keeps the owner its last microVM gave it, and an image its VMM's."""
        files = []
        for install in _listed(self.installs, "*"):
            files += _listed(install / "disks", "*")
            for image in _listed(install / "images", "*"):
                files += _listed(image, "*")
        held = set()
        for path in files:
            with suppress(FileNotFoundError):
                held.add(path.lstat().st_uid)
        return held

    def _claim_uid(self, machine_id: str, index: int | None = None) -> int:
        uid_claims.CLAIMS.mkdir(parents=True, exist_ok=True)
        held = self._held_uids()
        for uid in self.uids.microvm_uids():
            if uid in held:
                continue
            folder = self.jails / "firecracker" / str(uid)
            with suppress(FileExistsError):
                folder.mkdir()
                claimed = False
                try:
                    self._named(uid).write_text(machine_id)
                    if index is not None:
                        self._wired(uid).write_text(str(index))
                    claimed = uid_claims.claim(uid, self.owner)
                finally:
                    if not claimed:
                        shutil.rmtree(folder)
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
        env, hosts, chosen = spec.env, (), {}
        proxied = isinstance(spec.network, base.ProxyOnly)
        kept = self._kept(machine, proxied) if spec.restore else (None, {}, None)
        if proxied:
            chosen = {s: kept[1].get(s) or f"hostboxsec_{token_hex(16)}"
                      for s in spec.network.secrets if self.grant(s)}  # fmt: skip
            trust = dict.fromkeys(base.TRUST, base.BUNDLE) if chosen else {}
            env = env | chosen | trust
            hosts = spec.network.hosts
        made = (spec, proxied, env, hosts, chosen, kept)
        vm = await asyncio.to_thread(self._claimed, *made)
        try:
            await asyncio.to_thread(self._launch, vm, spec)
        except (base.RuntimeUnavailable, base.ImageMissing, OSError):
            await asyncio.to_thread(self._reclaim, vm)
            raise
        if not spec.restore:
            return vm
        base.step("load")
        filled = self.filled
        try:
            if filled:  # its own hold, inside the fill's way to fail
                await self._load_filled(vm)
            else:
                await asyncio.to_thread(self._held_off, vm, True)
                await self._api(vm, "PUT", "/snapshot/load", LOAD)
        except _Refused as refused:
            await asyncio.to_thread(self._reclaim, vm)
            self._refuse_image(machine, self.images / machine / "state", refused)
        except OSError:  # a launched VMM is not left for a later call to reclaim
            await asyncio.to_thread(self._reclaim, vm)
            raise
        vm = await self._saved(replace(vm, phase="owned" if filled else "paused"))
        self._reached("load")
        return vm

    async def _load_filled(self, vm: _Vm) -> None:
        """The load on the `Uffd` backend, its faults served from the image, then the
        VMM frozen, so that no thread of it reads a page unwritten, and the image's
        data written onto its memory. Whatever fails, the load's refusal too, which
        may be of this backend, ends the VMM, keeps the image, and fails retryably."""
        (stop, told), listener, tasks, image = os.pipe(), None, [], None
        try:
            await asyncio.to_thread(self._held_off, vm, True)
            image = os.open(self.images / vm.machine_id / "mem", READ)
            listener = userfault.listen(self._jail(vm))
            made = (listener, image, vm.mem_mib * 2**20, vm.uid, stop)
            load = self._api(vm, "PUT", "/snapshot/load", FILLED)
            serving, loading = tasks = [asyncio.ensure_future(asyncio.to_thread(
                userfault.serve, *made)), asyncio.ensure_future(load)]  # fmt: skip
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            if not serving.done():  # It ends first only failing, and the load may wait.
                await asyncio.wait([loading])
                if loading.exception() is None:
                    await asyncio.to_thread(self._frozen, vm, True)
                os.write(told, b".")
            served, failed = await serving, loading.exception()
            if failed is not None:  # Of this backend, maybe, not of the image.
                raise OSError(f"its load failed: {failed}") from failed
            await asyncio.to_thread(self._write_image, vm, *served)
        except (OSError, asyncio.CancelledError) as why:
            self.filled, machine = False, vm.machine_id
            logging.warning("%s: its memory was not filled (%s): it and every resume "
                            "after it map their images", machine,
                            str(why) or "cancelled")  # fmt: skip
            await asyncio.to_thread(self._reclaim, vm)  # A frozen VMM dies of SIGKILL.
            if isinstance(why, asyncio.CancelledError):
                raise
            unfilled = base.RuntimeUnavailable(f"{machine}: its memory was not filled")
            raise unfilled from why
        finally:
            os.write(told, b".")
            for loading in tasks[1:]:  # The handler's thread ends on `stop` alone.
                loading.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with suppress(OSError):
                self._frozen(vm, False)
            if listener is not None:
                listener.close()
            for descriptor in (image, stop, told):
                descriptor is None or os.close(descriptor)
            (self._jail(vm) / userfault.NAME).unlink(missing_ok=True)

    def _frozen(self, vm: _Vm, frozen: bool) -> None:
        """Freezes the VMM's cgroup and returns once every thread in it is, or thaws."""
        group, deadline = self._group(vm), time.monotonic() + 5
        (group / "cgroup.freeze").write_text(str(int(frozen)))
        while frozen and "frozen 1" not in (group / "cgroup.events").read_text():
            if time.monotonic() > deadline:
                raise OSError("its VMM was not frozen within 5 s")
            time.sleep(0.001)

    def _refuse_image(self, machine: str, path: Path, why: object) -> NoReturn:
        logging.error(
            "%s cannot be read (%s): the memory image of %s cannot be resumed, and "
            "`hostbox start %s` boots it from its disk without what its memory held",
            path, why, machine, machine,
        )  # fmt: skip
        raise base.ImageMissing(machine, f"{path.name}: {why}")

    def _kept(self, machine: str, proxied: bool) -> tuple[int | None, dict, Path]:
        """The network and placeholders the guest's memory holds, from a record the
        files an older release reads must match, or, with none, from those files."""
        image = self.images / machine
        record = image / "meta"
        try:
            digest, _, body = record.read_bytes().partition(b"\n")
            if hashlib.sha256(body).hexdigest().encode() != digest:
                raise ValueError("its digest does not match what it holds")
            found = json.loads(body)
        except FileNotFoundError:
            path = image / "net"
            try:
                index = int(path.read_bytes().decode("ascii")) if proxied else None
            except (OSError, ValueError) as error:
                self._refuse_image(machine, path, error)
            return index, self._kept_secrets(machine) if proxied else {}, path
        except (OSError, ValueError) as error:
            self._refuse_image(machine, record, error)
        for name, data in _image_files(**found).items():
            beside = (image / name).read_bytes() if (image / name).exists() else None
            if beside != data:
                self._refuse_image(machine, image / name, f"not what {record} holds")
        return found["net"], found["secrets"], record

    def _held(self, machine: str, index: int | None, _: dict, path: Path) -> int:
        """The guest wakes on the address its memory holds, so the index is the one
        the image names or none: a guessed one could be another machine's."""
        if index not in net.GUESTS:
            self._refuse_image(machine, path, f"{index} names no machine network")
        if index in self._taken_nets(but=machine):
            self._refuse_image(machine, path, f"another machine holds network {index}")
        return index

    def _kept_secrets(self, machine: str) -> dict[str, str]:
        """The placeholders the guest's memory holds. An image with none has no
        file; one that cannot be read is never swapped for new placeholders."""
        path = self.images / machine / "secrets"
        try:
            found = json.loads(path.read_bytes())
        except FileNotFoundError:
            return {}
        except ValueError as error:
            self._refuse_image(machine, path, error)
        if not isinstance(found, dict) or not all(
            isinstance(v, str) and PLACEHOLDER.fullmatch(v) for v in found.values()
        ):
            self._refuse_image(machine, path, "not a map of placeholders")
        return found

    def _claimed(self, spec, proxied, env, hosts, chosen, kept) -> _Vm:
        """The disk's lock, a network, a uid, and the record that names them, all or
        none: a start cancelled before this thread runs has taken nothing. The
        network is chosen under the lock its record is written under, so two starts
        at once never take one."""
        machine, index = spec.machine_id, None
        self._lock(machine)
        with self.claiming:
            try:
                if proxied:
                    restore = spec.restore
                    index = self._held(machine, *kept) if restore else self._free_net()
                    env = env | net.proxy_env(index)
                uid = self._claim_uid(machine, index)
            except (OSError, ValueError, base.RuntimeUnavailable, base.ImageMissing):
                self._unlock(machine)
                raise
            phase = "loading" if spec.restore else "booting"
            vm = _Vm(
                spec.instance_id, machine, uid, spec.run, env,
                datetime.now(UTC).isoformat(), phase, spec.mem_mib, index, hosts,
                chosen, root=self._root(spec.template_id, spec.template_digest).name,
            )  # fmt: skip
            try:
                return self._save(vm)
            except OSError:
                self._reclaim(vm)
                raise

    async def _request(self, vm: _Vm, method: str, path: str, body: dict):
        held = _held_socket(self._jail(vm), "fc.sock", vm.uid)
        try:
            uds = f"/proc/self/fd/{held}"
            transport = httpx.AsyncHTTPTransport(uds=uds, verify=False)
            async with httpx.AsyncClient(
                transport=transport, timeout=SNAPSHOT_SECONDS, trust_env=False
            ) as client:
                return await client.request(method, f"http://x{path}", json=body)
        finally:
            os.close(held)

    async def _api(self, vm: _Vm, method: str, path: str, body: dict) -> None:
        deadline = time.monotonic() + BOOT_SECONDS
        while True:
            try:
                reply = await self._request(vm, method, path, body)
                break
            except (httpx.TransportError, FileNotFoundError) as error:
                if time.monotonic() > deadline or not self._alive(vm):
                    raise base.RuntimeUnavailable(str(error)) from error
                await asyncio.sleep(0.002)
        if 400 <= reply.status_code < 500:
            raise _Refused(f"{path}: {reply.text[:300]}")
        if reply.status_code >= 300:
            said = f"{path}: {reply.status_code} {reply.text[:300]}"
            raise base.RuntimeUnavailable(said)

    def _drop_image(self, machine_id: str) -> None:
        doomed = self.images / f".{machine_id}"
        shutil.rmtree(doomed, ignore_errors=True)
        with suppress(FileNotFoundError):
            (self.images / machine_id).rename(doomed)
        durable.sync(self.images)
        shutil.rmtree(doomed, ignore_errors=True)

    def _unlink_image(self, vm: _Vm) -> None:
        self._drop_image(vm.machine_id)
        jail = self._jail(vm)
        for name in ("state", "mem"):
            (jail / name).unlink(missing_ok=True)
        durable.sync(jail)

    def _held_off(self, vm: _Vm, held: bool) -> None:
        """No packet reaches a restored guest's device until its memory is owned: a
        device's write between the read and the write back of its page would be lost."""
        if vm.net is not None:
            for argv in net.held(vm.uid) if held else net.let_in(vm.uid):
                _run(*argv)

    def _own_memory(self, vm: _Vm) -> None:
        size, image = vm.mem_mib * 2**20, self.images / vm.machine_id / "mem"
        try:
            pids = (self._group(vm) / "cgroup.procs").read_text().split()
        except FileNotFoundError:
            return None
        group = f"/{SLICE.name}/{vm.uid}"
        for pid in pids:
            try:
                process = os.open(PROC / pid, HELD_FOLDER)
            except (FileNotFoundError, ProcessLookupError):
                continue
            try:  # The folder held, the process is checked as still the instance's.
                if not _proc_text(process, "cgroup").rstrip("\n").endswith(group):
                    continue
                spans = _guest_spans(_proc_text(process, "maps"), size)
                if spans:
                    try:
                        return _owned(process, spans, image)
                    except OSError as error:
                        logging.warning("%s: its memory is not owned (%s): it runs "
                                        "on its image's pages, slower",
                                        vm.machine_id, error)  # fmt: skip
                        return None
            except (FileNotFoundError, ProcessLookupError):
                continue
            finally:
                os.close(process)
        logging.warning("%s: no mapping of its memory image was found: it runs on "
                        "its image's pages, slower", vm.machine_id)  # fmt: skip

    def _write_image(self, vm: _Vm, pid: int, spans: list, loaded: set[int]) -> None:
        """The image's data onto the memory of the VMM that was served, checked as
        still the instance's. Raises OSError unless every page is written."""
        process = os.open(PROC / str(pid), HELD_FOLDER)
        try:
            if not _proc_text(process, "cgroup").endswith(f"/{SLICE.name}/{vm.uid}\n"):
                raise OSError("its VMM was not found")
            _owned(process, spans, self.images / vm.machine_id / "mem", loaded)
        finally:
            os.close(process)

    async def _resume(self, vm: _Vm) -> _Vm:
        base.step("resume")
        # Once the network is let in or the vCPUs run, the guest may write its memory,
        # and a copy would undo those writes: the record says it is owned first.
        if vm.phase == "paused":
            await asyncio.to_thread(self._own_memory, vm)
            vm = await self._saved(replace(vm, phase="owned"))
        await asyncio.to_thread(self._held_off, vm, False)
        await asyncio.to_thread(self._unlink_image, vm)
        self._reached("removal")
        await self._api(vm, "PATCH", "/vm", {"state": "Resumed"})
        return await self._wait_ready(vm, restored=True)

    async def _connect(self, vm: _Vm) -> base.ByteStream:
        try:
            async with asyncio.timeout(CONNECT_SECONDS):
                held = _held_socket(self._jail(vm), "v.sock", vm.uid)
                try:
                    path = f"/proc/self/fd/{held}"
                    reader, writer = await asyncio.open_unix_connection(path)
                finally:
                    os.close(held)
                writer.write(b"CONNECT 52\n")
                if (await reader.readline()).startswith(b"OK"):
                    return reader, writer
                writer.close()
        except OSError as error:
            raise base.RuntimeUnavailable(f"vsock: {error!r}") from error
        raise base.RuntimeUnavailable("the guest agent is not listening")

    async def _wait_ready(self, vm: _Vm, restored: bool = False) -> _Vm:
        vm = await asyncio.to_thread(self._rooted, vm)
        deadline = time.monotonic() + BOOT_SECONDS
        while self._alive(vm):
            base.step("boot" if vm.phase == "booting" else "wake")
            with suppress(base.RuntimeUnavailable):
                connection = await self._connect(vm)
                base.step("agent")
                try:
                    await wire.stats(connection)
                    await self._clock(vm)
                    if not restored and vm.secrets:
                        await self._trust(vm)
                    break
                finally:
                    connection[1].close()
            if time.monotonic() > deadline:
                raise base.RuntimeUnavailable(
                    "boot timed out: the guest agent did not answer"
                )
            await asyncio.sleep(0.002)
        else:
            return vm
        if restored:
            await self._reseed(vm)
        lacks = await asyncio.to_thread(self._lacks, vm)
        return await self._saved(replace(vm, phase="ready", lacks=lacks))

    def _rooted(self, vm: _Vm) -> _Vm:
        """A record from before `root` names none: the jail's link to the root file
        the instance booted names it, and the record is written with it."""
        if vm.root:
            return vm
        with suppress(OSError):
            held = (self._jail(vm) / "rootfs").stat()
            for path, found in _sized(self.templates, "*.ext4"):
                if (found.st_dev, found.st_ino) == (held.st_dev, held.st_ino):
                    return self._save(replace(vm, root=path.name))
        return vm

    def _found(self, vm: _Vm) -> set[str]:
        """What an instance on the machine's root learned its agent lacks."""
        with suppress(OSError, ValueError, TypeError, AttributeError):
            found = json.loads((self.agents / f"{vm.machine_id}.json").read_bytes())
            if found.get("root") == vm.root:
                return {f for f in found.get("lacks") if f in ("clock", "reseed")}
        return set()

    def _lacks(self, vm: _Vm, *frames: str) -> tuple[str, ...]:
        """Each frame learned lacking is kept for the machine's root, since a boot
        sends no reseed to find out again; an instance on another root lacking none
        ends that."""
        lacks = {*self.old_agents.get(vm.instance_id, ()), *frames, *self._found(vm)}
        record = self.agents / f"{vm.machine_id}.json"
        if not lacks:
            record.unlink(missing_ok=True)
            return ()
        known = {"root": vm.root, "lacks": sorted(lacks)}
        durable.write(record, json.dumps(known).encode())
        self.old_agents[vm.instance_id] = tuple(sorted(lacks))
        return self.old_agents[vm.instance_id]

    async def _reseed(self, vm: _Vm) -> None:
        """A restored guest is not ready until its kernel has fresh random bytes."""
        for _ in range(RESEED_TRIES):
            try:
                connection = await self._connect(vm)
                try:
                    return await wire.reseed(connection, CLOCK_SECONDS)
                finally:
                    connection[1].close()
            except wire.NoReseed:
                await asyncio.to_thread(self._lacks, vm, "reseed")
                return logging.warning("%s: %s", vm.instance_id, OLD_SEED)
            except base.RuntimeUnavailable as error:
                why = error
        raise base.RuntimeUnavailable(
            f"{vm.instance_id}: the guest's random pool was not reseeded: {why}"
        )

    async def _set_clock(self, vm: _Vm) -> str | None:
        """Why the guest's clock is still not the host's, or None."""
        try:
            connection = await self._connect(vm)
            try:
                guest = await wire.set_clock(connection, CLOCK_SECONDS)
            finally:
                connection[1].close()
        except wire.NoClock:
            await asyncio.to_thread(self._lacks, vm, "clock")
            logging.warning("%s: %s", vm.instance_id, OLD_AGENT)
            return None
        except base.RuntimeUnavailable as error:
            return f"{error}"
        if guest is None:
            return None
        behind = (time.time_ns() - guest) / 1e9
        return f"the guest refused it, and its clock is {behind:.1f} s behind"

    async def _clock(self, vm: _Vm) -> None:
        """A failed set leaves the guest ready, and each reconciler tick tries again."""
        for _ in range(CLOCK_TRIES):
            if (why := await self._set_clock(vm)) is None:
                return self.unclocked.discard(vm.instance_id)
        if vm.instance_id not in self.unclocked:
            said = f"the clock was not set and may be behind: {why}; trying each tick"
            logging.warning("%s: %s", vm.instance_id, said)
        self.unclocked.add(vm.instance_id)

    async def set_clocks(self) -> None:
        async def again(id: str) -> None:
            vm = self._read(id)
            if vm is None or vm.phase != "ready" or not self._alive(vm):
                self.unclocked.discard(id)
            elif await self._set_clock(vm) is None:
                self.unclocked.discard(id)
                logging.info("%s: the clock is set", id)

        await asyncio.gather(*map(again, [*self.unclocked]))

    async def _trust(self, vm: _Vm) -> None:
        """The guest's bundle in /run, which a memory image keeps and a boot empties."""
        await asyncio.to_thread(self._authority)
        if self.ca is None:
            raise base.RuntimeUnavailable("the install has no certificate authority")
        given = self.ca["cert"].encode()
        spec = base.ExecSpec([*base.SHELL, WRITE_BUNDLE], "/", {}, given, "init", 30)
        if (await (await self._exec(vm, spec)).wait()).exit_code:
            raise base.RuntimeUnavailable(f"{vm.instance_id} took no bundle")

    @_declared
    async def ensure_instance(self, spec: base.InstanceSpec) -> base.InstanceStatus:
        base.step("claim")
        vm = self._read(spec.instance_id)
        if vm is not None and vm.phase == "loading":
            await asyncio.to_thread(self._reclaim, vm)
            vm = None
        vm = vm or await self._start(spec)
        if vm.phase in ("paused", "owned") and self._alive(vm):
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
        return base.InstanceStatus(vm.instance_id, vm.machine_id, phase, reason, begun)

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
        for user, command, seconds in base.GRACE if grace_seconds else ():
            with suppress(base.RuntimeUnavailable, TimeoutError):
                async with asyncio.timeout(seconds + FLUSH_SECONDS):
                    await self._inside(vm, [*base.SHELL, command], user, seconds)
        with suppress(base.RuntimeUnavailable, TimeoutError):
            async with asyncio.timeout(grace_seconds + FLUSH_SECONDS):
                if grace_seconds:
                    wait = [*base.SHELL, SETTLE]
                    await self._inside(vm, wait, "init", grace_seconds)
                await self._inside(vm, ["sync"], "init", FLUSH_SECONDS)

    @_declared
    async def destroy_instance(self, instance_id: str, grace_seconds: int = 0) -> None:
        vm = self._read(instance_id)
        if vm is None:
            return await asyncio.to_thread(self._drop_stray, instance_id)
        if vm.phase == "ready" and self._alive(vm):
            await self._flush(vm, grace_seconds)
        await asyncio.to_thread(self._reclaim, vm)

    def _release(self, vm: _Vm) -> None:
        self._free(vm.uid, vm.instance_id, vm.net is not None, vm.machine_id)

    def _free(self, uid: int, name: str, wired: bool, machine: str | None) -> None:
        group = SLICE / str(uid)
        deadline = time.monotonic() + FLUSH_SECONDS
        while group.exists():
            with suppress(OSError):
                for pid in (group / "cgroup.procs").read_text().split():
                    os.kill(int(pid), signal.SIGKILL)
                group.rmdir()
            if time.monotonic() > deadline:
                raise base.RuntimeUnavailable(f"{name} is still there")
            time.sleep(0.001)
        if wired:
            self._leave(uid)
        if (NETNS / f"hostbox-{uid}").exists():
            _run(*net.on_host(["ip", "netns", "delete", f"hostbox-{uid}"]))
        if machine is not None:
            self._give_back(machine)
        uid_claims.release(uid)

    def _give_back(self, machine_id: str) -> None:
        """Each file the instance leaves goes back to root, or its uid stays claimed."""
        image = self.images / machine_id
        files = [self._disk(machine_id), *_listed(image, "*")]
        for path in files + _listed(self.images / f".{machine_id}", "*"):
            folder = os.open(path.parent, FOLDER)
            try:
                descriptor = os.open(path.name, READ, dir_fd=folder)
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ELOOP):
                    raise
                continue
            finally:
                os.close(folder)
            try:
                owners = os.fstat(descriptor)[4:6]
                if max(owners) >= self.uids.first:
                    os.fchown(descriptor, 0, 0)
            finally:
                os.close(descriptor)

    def _reclaim(self, vm: _Vm) -> None:
        if self._owns(vm):
            self._release(vm)
        else:
            self._give_back(vm.machine_id)
        shutil.rmtree(self._jail(vm), ignore_errors=True)
        self._unlock(vm.machine_id)
        self._record(vm.instance_id).unlink(missing_ok=True)
        self.old_agents.pop(vm.instance_id, None)
        self._named(vm.uid).unlink(missing_ok=True)
        self._wired(vm.uid).unlink(missing_ok=True)
        with suppress(FileNotFoundError):  # a destroy running at once took it first
            self._jail(vm).parent.rmdir()

    @_declared
    async def list_instances(self) -> list[base.InstanceStatus]:
        await asyncio.to_thread(self._mended)
        found = [self._status(vm) for vm in self._vms()]
        now = datetime.now(UTC)
        return found + [
            base.InstanceStatus(name, "", "exited", "exited", now)
            for name in await asyncio.to_thread(self._strays)
        ]

    def _punched(self, vm: _Vm, descriptor: int) -> None:
        """Firecracker writes the pages the guest never touched, as zeros."""
        try:
            _sparse(descriptor)
        except OSError as error:
            logging.warning("%s: its memory image keeps blocks of zeros (%s)",
                            vm.machine_id, error)  # fmt: skip

    def _keep_image(self, vm: _Vm) -> None:
        temporary = self.images / f".{vm.machine_id}"
        shutil.rmtree(temporary, ignore_errors=True)
        temporary.mkdir()
        folder = os.open(temporary, FOLDER)
        try:
            for name in ("state", "mem"):
                os.rename(self._jail(vm) / name, temporary / name)
                bad = base.RuntimeUnavailable(f"{vm.instance_id}: a bad {name}")
                descriptor = _open_file(name, folder, bad, True, READ | os.O_RDWR)
                try:  # whatever the pinned Firecracker's default for its own sync
                    if name == "mem":
                        self._punched(vm, descriptor)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except base.RuntimeUnavailable:
            shutil.rmtree(temporary, ignore_errors=True)
            raise
        finally:
            os.close(folder)
        kept = {"run": vm.run, "net": vm.net, "secrets": vm.secrets}
        body = json.dumps(kept).encode()
        files = {n: d for n, d in _image_files(**kept).items() if d is not None}
        files["meta"] = hashlib.sha256(body).hexdigest().encode() + b"\n" + body
        only = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        for name, data in files.items():
            with os.fdopen(os.open(temporary / name, only, 0o600), "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
        durable.sync(temporary)
        temporary.rename(self.images / vm.machine_id)
        durable.sync(self.images)

    @_declared
    async def suspend_instance(self, instance_id: str) -> None:
        vm = self._read(instance_id)
        if vm is None or (self.images / vm.machine_id).exists():
            return
        if not self._alive(vm):
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        if vm.phase == "ready":
            await self._flush(vm)
        vm = await self._saved(replace(vm, phase="suspended"))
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
                size = sum(file.lstat().st_blocks * 512 for file in image.iterdir())
                with os.fdopen(os.open(image / "run", READ)) as file:
                    run = file.read()
                found.append(base.ImageInfo(image.name, run, size))
        return found

    def _ready(self, instance_id: str) -> _Vm:
        vm = self._read(instance_id)
        if vm is None or vm.phase != "ready" or not self._alive(vm):
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        return vm

    async def _exec(self, vm: _Vm, spec: base.ExecSpec) -> _Exec:
        token = spec.env.get(base.EXEC_TOKEN, uuid4().hex)
        machine = vm.env if spec.user == "agent" else {}
        env = {"HOME": base.HOMES[spec.user]} | machine | spec.env
        env |= {base.EXEC_TOKEN: token}
        with base.unsent():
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
        with base.unsent():
            vm = self._ready(instance_id)
        return await self._exec(vm, spec)

    async def end_orphan(self, instance_id: str, token: str) -> int | None:
        """The exit code of a command a dead hostboxd started, on the agent's word once
        it has killed and reaped it. None when the agent runs no such command or
        predates the frame, and the token's script ends what is left."""
        connection = await self._connect(self._ready(instance_id))
        try:
            ended = await wire.kill_token(connection, token)
        except wire.NoKillToken:
            return None
        finally:
            connection[1].close()
        return None if ended is None else ended.exit_code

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

    async def egress_counts(self) -> dict[tuple[str, str], int]:
        if self.proxy is None or self.proxy.poll() is not None:
            return {}
        said = await asyncio.to_thread(net.ask, self.control, {"counts": 1})
        return {(row["machine"], row["result"]): row["count"] for row in said["counts"]}

    async def egress_log(self, machine_id: str) -> dict | None:
        if self.proxy is None or self.proxy.poll() is not None:
            return {"since": None, "connections": []}
        said = await asyncio.to_thread(net.ask, self.control, {"log": machine_id})
        return said.get("log")

    async def mend_route(self) -> None:
        await asyncio.to_thread(self._mend_route)

    def _mend_route(self) -> None:
        """Under the wiring lock, so a route out half made or half removed is left to
        the join or the leaving that holds it. The NAT table wanted is nft's listing
        right after this run's own load, as for the host's table."""
        name, link = net.proxy_netns(self.install_id), net.out_link(self.install_id)
        with self.wiring:
            if not (NETNS / name).exists() or not net.owns(self.install_id):
                self.nat_wanted = None
                return
            try:
                listed = net.listed_nat(self.install_id)
                if listed is None or listed != self.nat_wanted:
                    net.run(["nft", "-f", "-"], net.nat(self.install_id))
                    if self.nat_wanted is not None or listed is None:
                        found = "missing" if listed is None else "changed"
                        logging.warning("the table ip %s was %s: loaded it again",
                                        name, found)  # fmt: skip
                    after = net.listed_nat(self.install_id)
                    # The first listing after a load is the baseline; no later one
                    # replaces it, so a table changed during a repair is repaired again.
                    if after is None or after != (self.nat_wanted or after):
                        raise base.RuntimeUnavailable(f"table ip {name} did not load")
                    self.nat_wanted = after
                if net.open_forward(self.install_id):
                    said = "the forward rules for %s were missing: inserted them again"
                    logging.warning(said, link)
            except (base.RuntimeUnavailable, OSError) as why:
                said = f"the egress proxy's route out {link} lost its rules in the "
                said += f"host's firewall, and putting them back failed: {why}"
                raise base.RuntimeUnavailable(said) from why

    async def update_egress(self, instance_id: str, network: base.NetworkSpec) -> None:
        """The policy reads each machine's hosts from `allowed`, not `network`."""
        if self.allowed is None:
            raise base.Unsupported("egress")
        if self._ready(instance_id).net is None:
            raise base.RuntimeUnavailable(f"{instance_id} has no network")
        await asyncio.to_thread(self._mended)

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
