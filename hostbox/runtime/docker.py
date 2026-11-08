import asyncio
import json
import tarfile
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from hostbox.domain.capabilities import DOCKER, Capabilities
from hostbox.domain.types import Template
from hostbox.runtime import base, uid_claims
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker_socket import Engine, frames
from hostbox.runtime.held_output import HeldOutput
from hostbox.runtime.uid_claims import UID_FLOOR, UID_STRIDE

INSTALL, MACHINE, INSTANCE = "hostbox.install", "hostbox.machine", "hostbox.instance"
GIB, ENV = "hostbox.disk_gib", "hostbox.env"
TEMPLATE = "hostbox.template"
UID = "hostbox.uid"
USERS = {"agent": 0, "init": 1, "desktop": 2}
HOMES = (("home", "agent", 0o755), ("desktop", "desktop", 0o700))
SNAPSHOT, SNAPSHOT_BYTES = "hostbox.snapshot", "hostbox.snapshot_bytes"
HELPER = "hostbox.helper"
COPY = (
    "find /to -mindepth 1 -delete && cp -a /from/. /to/ && "
    "for user in 0 1 2; do find /to -uid $(($1 + user)) "
    "-exec chown -h $(($2 + user)):$(($2 + user)) {} + || exit 1; done && "
    "du -sB1 /to | cut -f1"
)
COPY_CAPS = ["CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "FSETID"]
MIN_MEM_MIB = 256
OOM_POLLS, OOM_POLL_SECONDS = 10, 0.05
NOFILE = 65_536
IO_BPS, IO_OPS = 50 * 2**20, 1000
LOG_CAP = {"max-size": "1m", "max-file": "1", "compress": "false"}
LAYERS = ("upper", "work", "lower")
LAUNCH = ["bash", "-c", 'exec -- "$@"', "bash"]
KILL_SECONDS = 5


def launched(argv: list[str], user: str) -> list[str]:
    return argv if user == "init" or argv[0] == "bash" else [*LAUNCH, *argv]


def disk_volumes(machine_id: str, layers: tuple[str, ...] = LAYERS) -> list[str]:
    made = [f"hostbox-{layer}-{machine_id}" for layer in layers]
    return [*made, f"hostbox-disk-{machine_id}"]


def snapshot_volumes(snapshot_id: str) -> tuple[str, str]:
    """A volume has no rename: the empty seal, made last, says the copy is whole."""
    return f"hostbox-copy-{snapshot_id}", f"hostbox-snapshot-{snapshot_id}"


def disk_options(upper: str, work: str, lower: str) -> dict[str, str]:
    layers = f"lowerdir={lower},upperdir={upper},workdir={work}"
    return {"type": "overlay", "device": "overlay", "o": f"{layers},nosuid,nodev"}


def _project(uid: int) -> int:
    return (uid - UID_FLOOR) // UID_STRIDE


def _disk_info(
    machine_id: str, volumes: list[str], found: dict[str, dict[str, str]]
) -> base.DiskInfo:
    gib = int(found.get(volumes[-1], {}).get(GIB, 0))
    return base.DiskInfo(machine_id, gib * 2**30, found.keys() >= set(volumes))


def run_as(uid: int, user: str) -> str:
    return f"{uid + USERS[user]}:{uid + USERS[user]}"


def exec_as(labels: dict[str, str], user: str) -> str:
    """An instance from before the uid label runs its image's users, by name."""
    return run_as(int(labels[UID]), user) if UID in labels else user


def disk_tree(uid: int) -> bytes:
    headers = []
    for name, user, mode in HOMES:
        folder = tarfile.TarInfo(name)
        folder.type, folder.mode = tarfile.DIRTYPE, mode
        folder.uid = folder.gid = uid + USERS[user]
        headers.append(folder.tobuf())
    return b"".join(headers) + bytes(2 * tarfile.BLOCKSIZE)


def io_limits(device: str) -> dict[str, list[dict[str, Any]]]:
    return {
        f"BlkioDevice{way}": [{"Path": device, "Rate": rate}]
        for way, rate in (
            ("ReadBps", IO_BPS), ("WriteBps", IO_BPS),
            ("ReadIOps", IO_OPS), ("WriteIOps", IO_OPS),
        )
    }  # fmt: skip


def create_body(
    spec: base.InstanceSpec,
    uid: int,
    cgroup_parent: str | None = None,
    device: str | None = None,
) -> dict[str, Any]:
    disk = f"hostbox-disk-{spec.machine_id}"
    init = uid + USERS["init"]
    parent = {"CgroupParent": cgroup_parent} if cgroup_parent else {}
    limits = io_limits(device) if device else {}
    return {
        "Image": spec.template_digest,
        "Entrypoint": ["/usr/local/bin/hostbox-init"],
        "User": run_as(uid, "init"),
        "Labels": {
            ENV: json.dumps(spec.env),
            INSTALL: spec.install_id,
            MACHINE: spec.machine_id,
            INSTANCE: spec.instance_id,
            "hostbox.run": spec.run,
            UID: str(uid),
        },
        "HostConfig": {
            "NetworkMode": "none",
            "ReadonlyRootfs": True,
            "Tmpfs": {
                "/tmp": "rw,exec,nosuid,nodev,size=256m,nr_inodes=65536",
                "/run": "rw,nosuid,nodev,noexec,size=16m,nr_inodes=4096,"
                f"uid={init},gid={init},mode=0755",
                "/dev/shm": "rw,nosuid,nodev,noexec,size=64m,nr_inodes=4096",
            },
            "Mounts": [{"Type": "volume", "Source": disk, "Target": "/data"}],
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Memory": spec.mem_mib * 2**20,
            "MemorySwap": spec.mem_mib * 2**20,
            "NanoCpus": spec.vcpus * 10**9,
            "PidsLimit": 512,
            "Ulimits": [{"Name": "nofile", "Soft": NOFILE, "Hard": NOFILE}],
            "LogConfig": {"Type": "local", "Config": LOG_CAP},
            **parent,
            **limits,
        },
    }


def copy_body(
    image: str,
    source: str,
    target: str,
    install_id: str,
    cgroup_parent: str | None,
    uids: tuple[int, int],
) -> dict[str, Any]:
    parent = {"CgroupParent": cgroup_parent} if cgroup_parent else {}
    mounts = [
        {"Type": "volume", "Source": source, "Target": "/from", "ReadOnly": True},
        {"Type": "volume", "Source": target, "Target": "/to"},
    ]
    return {
        "Image": image, "User": "0",
        "Entrypoint": ["/bin/sh", "-c", COPY, "copy", *map(str, uids)],
        "Labels": {HELPER: install_id},
        "HostConfig": {
            "NetworkMode": "none", "ReadonlyRootfs": True, "Mounts": mounts,
            "CapDrop": ["ALL"], "CapAdd": COPY_CAPS,
            "SecurityOpt": ["no-new-privileges"], **parent,
        },
    }  # fmt: skip


def _status(inspected: dict[str, Any]) -> base.InstanceStatus:
    state, labels = inspected["State"], inspected["Config"]["Labels"]
    phase = {"running": "ready", "created": "starting"}.get(state["Status"], "exited")
    signalled = "oom" if state["OOMKilled"] else "killed"
    ended = signalled if state["ExitCode"] == 137 else "exited"
    reason = ended if phase == "exited" else None
    begun = datetime.fromisoformat(state["StartedAt"])
    return base.InstanceStatus(labels[INSTANCE], labels[MACHINE], phase, reason, begun)


class _Exec(HeldOutput):
    def __init__(self, runtime, container, user, spec, exec_id, token, reader, writer):
        super().__init__()
        self.runtime, self.container, self.user = runtime, container, user
        self.exec_id, self.token = exec_id, token
        self.killed = False
        self.ended = asyncio.create_task(
            self.follow(reader, writer, spec.timeout_seconds)
        )

    async def pump(self, reader) -> None:
        async for stream, data in frames(reader, lambda: self.cut.add("stdout")):
            await self.hold(stream, data)

    async def running(self) -> bool:
        with suppress(base.RuntimeUnavailable):
            request = self.runtime.engine.request
            found, inspected = await request("GET", f"/exec/{self.exec_id}/json")
            return found != 200 or inspected["Running"]
        return True

    async def deadline(self, pump, timeout_seconds) -> bool:
        await asyncio.wait({pump}, timeout=timeout_seconds)
        if pump.done():
            return False
        alive = await self.running()
        self.release()
        if alive:
            await self.kill()
        await asyncio.wait({pump}, timeout=KILL_SECONDS)
        if not pump.done():
            self.cut.add("stdout")
        return alive

    async def follow(self, reader, writer, timeout_seconds) -> base.ExitStatus:
        pump = asyncio.create_task(self.pump(reader))
        try:
            timed_out = await self.deadline(pump, timeout_seconds)
        finally:
            pump.cancel()
            writer.close()
            self.chunks.put_nowait(None)
        if timed_out:
            return base.ExitStatus(124, None, True, False)
        request = self.runtime.engine.request
        found, inspected = await request("GET", f"/exec/{self.exec_id}/json")
        code = inspected["ExitCode"] if found == 200 else None
        guest = await self.guest()
        lost = guest is not None and code == 128 and not guest["State"]["Running"]
        if code is None or guest is None or inspected.get("Running") or lost:
            return base.ExitStatus(137, 9, False, False)
        oomed = code == 137 and not self.killed and await self.oom_seen()
        return base.ExitStatus(code, code - 128 if code > 128 else None, False, oomed)

    async def guest(self) -> dict[str, Any] | None:
        path = f"/containers/{self.container}/json"
        found, guest = await self.runtime.engine.request("GET", path)
        return guest if found == 200 else None

    async def oom_seen(self) -> bool:
        for _ in range(OOM_POLLS):
            guest = await self.guest()
            if guest is None or guest["State"]["OOMKilled"]:
                return guest is not None
            await asyncio.sleep(OOM_POLL_SECONDS)
        return False

    async def kill(self) -> None:
        self.killed = True
        argv = base.kill_by_token(self.token)
        with suppress(base.RuntimeUnavailable):
            await self.runtime.capture(self.container, argv, self.user)


class DockerRuntime:
    kind = "docker"

    def __init__(
        self,
        install_id: str,
        engine: Engine | None = None,
        cgroup_parent: str | None = None,
        pool: DiskPool | None = None,
    ) -> None:
        self.install_id = install_id
        self.engine = engine or Engine()
        self.cgroup_parent = cgroup_parent
        self.pool = pool
        self.picking_uid = asyncio.Lock()
        self.held_uids: set[int] = set()
        self._copying: set[str] = set()

    def capabilities(self) -> Capabilities:
        return replace(DOCKER, disk_limit=self.pool is not None)

    async def version(self) -> str:
        return (await self.engine.request("GET", "/version"))[1]["Version"]

    async def list_templates(self) -> list[Template]:
        return [
            Template(
                id=image["Labels"][TEMPLATE], version=image["Id"][7:19],
                digest=image["Id"], desktop=False, min_mem_mib=MIN_MEM_MIB,
            )
            for image in await self._labelled("images/json", TEMPLATE)
            if f"hostbox-template-{image['Labels'][TEMPLATE]}:latest"
            in (image["RepoTags"] or ())
        ]  # fmt: skip

    async def _list(self, kind: str, *labels: str) -> list[dict[str, Any]]:
        return await self._labelled(kind, f"{INSTALL}={self.install_id}", *labels)

    async def _labelled(
        self, kind: str, *labels: str, **filters: list[str]
    ) -> list[dict[str, Any]]:
        query = quote(json.dumps({"label": list(labels), **filters}))
        _, found = await self.engine.request("GET", f"/{kind}?all=1&filters={query}")
        return (found["Volumes"] or []) if kind == "volumes" else found

    async def _volume_labels(self, volume_name: str) -> dict[str, str] | None:
        found, volume = await self.engine.request("GET", f"/volumes/{volume_name}")
        return None if found == 404 else volume["Labels"] or {}

    async def _owner(self, volume_name: str) -> str | None:
        labels = await self._volume_labels(volume_name)
        return None if labels is None else labels.get(INSTALL, "")

    def _volumes(self, machine_id: str) -> list[str]:
        return disk_volumes(machine_id, () if self.pool else LAYERS)

    async def _disk_owners(self, machine_id: str) -> set[str | None]:
        return {await self._owner(name) for name in self._volumes(machine_id)}

    async def _create_volume(self, name: str, **fields: Any) -> dict[str, Any]:
        labels = {INSTALL: self.install_id} | fields.pop("Labels")
        body = {"Name": name, "Labels": labels, **fields}
        return (await self.engine.request("POST", "/volumes/create", body))[1]

    async def _copy(self, source: str, target: str, uids: tuple[int, int]) -> int:
        """The engine makes a volume it is asked to mount, so the caller checks
        source first. A helper left by a dead hostboxd goes first: it would write
        the target."""
        templates = await self.list_templates()
        if not templates:
            raise base.RuntimeUnavailable("no template to run a copy in")
        request, name = self.engine.request, f"copy-{target}"
        path = f"/containers/{name}"
        await request("DELETE", f"{path}?force=1")
        image, parent = templates[0].digest, self.cgroup_parent
        body = copy_body(image, source, target, self.install_id, parent, uids)
        self._copying.add(name)
        try:
            await request("POST", f"/containers/create?name={name}", body)
            attach = f"{path}/attach?stream=1&stdout=1&stderr=1"
            reader, writer = await request("POST", attach, attach=True)
            await request("POST", f"{path}/start")
            said = b"".join([data async for _, data in frames(reader)])
            writer.close()
            _, ended = await request("POST", f"{path}/wait")
        finally:
            self._copying.discard(name)
            await request("DELETE", f"{path}?force=1")
        if ended is None or ended["StatusCode"]:
            raise base.RuntimeUnavailable(f"{name} failed: {said[-200:]!r}")
        return int(said.split()[-1])

    async def ensure_disk(self, machine_id, size_gib, source) -> None:
        *layers, disk = self._volumes(machine_id)
        owners = {await self._owner(name) for name in disk_volumes(machine_id)}
        if owners - {None, self.install_id}:
            raise base.DiskBusy(machine_id)
        if await self._owner(disk) is not None:
            return
        if source is not None:
            parts = {await self._owner(name) for name in snapshot_volumes(source)}
            if parts != {self.install_id}:
                raise base.DiskMissing(machine_id)
        labels = {MACHINE: machine_id}
        made = [await self._create_volume(n, Labels=labels) for n in layers]
        labels |= {GIB: str(size_gib)}
        async with self.picking_uid:
            uid = await self._free_uid()
        labels |= {UID: str(uid)}
        try:
            try:
                options = (
                    await self.pool.make(machine_id, _project(uid), size_gib)
                    if self.pool
                    else disk_options(*[volume["Mountpoint"] for volume in made])
                )
            except BaseException:
                uid_claims.release(uid)
                raise
            if source is not None:
                await self._restore(machine_id, source, uid, options)
            await self._create_volume(disk, Labels=labels, DriverOpts=options)
        finally:
            self.held_uids.discard(uid)
        if self.pool and source is not None:
            await self._remove_volumes(machine_id, disk_volumes(machine_id)[:1])

    async def _restore(
        self, machine_id: str, source: str, uid: int, options: dict[str, str]
    ) -> None:
        """The disk volume says a disk is whole, so it is made after the copy. A pool
        disk has no layer to copy into: a volume on its folder stands in for one."""
        target = disk_volumes(machine_id)[0]
        if self.pool:
            labels = {MACHINE: machine_id}
            await self._create_volume(target, Labels=labels, DriverOpts=options)
        await self._copy(snapshot_volumes(source)[0], target, (UID_FLOOR, uid))

    async def _free_uid(self) -> int:
        volumes = await self._labelled("volumes", UID)
        taken = {int(volume["Labels"][UID]) for volume in volumes} | self.held_uids
        uid = next(
            (
                uid
                for uid in uid_claims.disk_ranges()
                if uid not in taken and uid_claims.claim(uid, self.install_id)
            ),
            None,
        )
        if uid is None:
            raise base.RuntimeUnavailable("no guest uid range is free")
        self.held_uids.add(uid)
        return uid

    async def _disk_uid(self, machine_id: str) -> int:
        _, disk = await self.engine.request(
            "GET", f"/volumes/hostbox-disk-{machine_id}"
        )
        if UID not in disk["Labels"]:
            raise base.DiskMissing(machine_id)
        return int(disk["Labels"][UID])

    async def _remove_stranded_helpers(self, volume: str) -> None:
        """A copy this process is running ends by itself, and a delete would kill it."""
        label = f"{HELPER}={self.install_id}"
        for helper in await self._labelled("containers/json", label, volume=[volume]):
            if helper["Names"][0][1:] not in self._copying:
                path = f"/containers/{helper['Id']}?force=1"
                await self.engine.request("DELETE", path)

    async def _remove_volumes(self, id: str, names: Iterable[str]) -> None:
        for name in names:
            if await self._owner(name) == self.install_id:
                await self._remove_stranded_helpers(name)
                if (await self.engine.request("DELETE", f"/volumes/{name}"))[0] == 409:
                    raise base.DiskBusy(id)

    async def remove_disk(self, machine_id: str) -> None:
        volumes = disk_volumes(machine_id)
        labels = await self._volume_labels(volumes[-1])
        owners = {await self._owner(name) for name in volumes} - {None}
        if owners - {self.install_id}:
            if labels is not None and self.install_id not in owners:
                return
            raise base.DiskBusy(machine_id)
        if self.pool:
            for name in volumes:
                await self._remove_stranded_helpers(name)
            query = quote(json.dumps({"volume": volumes}))
            path = f"/containers/json?all=1&filters={query}"
            if (await self.engine.request("GET", path))[1]:
                raise base.DiskBusy(machine_id)
            await self.pool.remove(machine_id)
        await self._remove_volumes(machine_id, reversed(volumes))
        if labels and UID in labels:
            uid_claims.release(int(labels[UID]))

    async def save_snapshot(self, machine_id: str, snapshot_id: str) -> int:
        files, seal = snapshot_volumes(snapshot_id)
        saved = {s.snapshot_id: s.size_bytes for s in await self.list_snapshots()}
        if snapshot_id in saved:
            return saved[snapshot_id]
        owners = await self._disk_owners(machine_id)
        if None in owners:
            raise base.DiskMissing(machine_id)
        container = f"/containers/hostbox-{machine_id}/json"
        running = (await self.engine.request("GET", container))[0] == 200
        taken = {await self._owner(name) for name in (files, seal)}
        if running or owners != {self.install_id} or taken - {None, self.install_id}:
            raise base.DiskBusy(machine_id)
        uid = await self._disk_uid(machine_id)
        await self._create_volume(files, Labels={})
        size = await self._copy(self._volumes(machine_id)[0], files, (uid, UID_FLOOR))
        labels = {SNAPSHOT: snapshot_id, SNAPSHOT_BYTES: str(size)}
        await self._create_volume(seal, Labels=labels)
        return size

    async def remove_snapshot(self, snapshot_id: str) -> None:
        await self._remove_volumes(snapshot_id, snapshot_volumes(snapshot_id))

    async def list_snapshots(self) -> list[base.SnapshotInfo]:
        return [
            base.SnapshotInfo(v["Labels"][SNAPSHOT], int(v["Labels"][SNAPSHOT_BYTES]))
            for v in await self._list("volumes", SNAPSHOT)
        ]

    async def list_disks(self) -> list[base.DiskInfo]:
        found = {v["Name"]: v["Labels"] for v in await self._list("volumes", MACHINE)}
        machines = sorted({labels[MACHINE] for labels in found.values()})
        return [_disk_info(m, self._volumes(m), found) for m in machines]

    async def measure_disks(self) -> dict[str, int]:
        if self.pool:
            taken = await self.pool.taken()
            disks = [v["Labels"] for v in await self._list("volumes", UID)]
            return {d[MACHINE]: taken.get(_project(int(d[UID])), 0) for d in disks}
        path = "/system/df?type=volume"
        _, df = await self.engine.request("GET", path, timeout=120)
        use: dict[str, int] = {}
        for volume in df["Volumes"] or []:
            labels = volume["Labels"] or {}
            if labels.get(INSTALL) == self.install_id and MACHINE in labels:
                size = (volume["UsageData"] or {}).get("Size", 0)
                layer = max(size, 0) if GIB not in labels else 0
                use[labels[MACHINE]] = use.get(labels[MACHINE], 0) + layer
        return use

    async def ensure_instance(self, spec: base.InstanceSpec) -> base.InstanceStatus:
        path = f"/containers/hostbox-{spec.machine_id}"
        found, inspected = await self.engine.request("GET", f"{path}/json")
        if found == 404:
            owners = await self._disk_owners(spec.machine_id)
            if owners - {None, self.install_id}:
                raise base.DiskBusy(spec.machine_id)
            if None in owners:
                raise base.DiskMissing(spec.machine_id)
            if spec.restore:
                raise base.ImageMissing(spec.machine_id)
            create = f"/containers/create?name=hostbox-{spec.machine_id}"
            uid = await self._disk_uid(spec.machine_id)
            device = self.pool.device() if self.pool else None
            body = create_body(spec, uid, self.cgroup_parent, device)
            if (await self.engine.request("POST", create, body))[0] == 404:
                raise base.RuntimeUnavailable(f"no template {spec.template_digest}")
            return await self.ensure_instance(spec)
        labels = inspected["Config"]["Labels"]
        mine = labels.get(INSTALL) == self.install_id
        if not mine or labels.get(INSTANCE) != spec.instance_id:
            raise base.DiskBusy(spec.machine_id)
        if inspected["State"]["Status"] == "created":
            tree = disk_tree(int(labels[UID]))
            await self.engine.request("PUT", f"{path}/archive?path=/data", tree)
            await self.engine.request("POST", f"{path}/start")
            _, inspected = await self.engine.request("GET", f"{path}/json")
        return _status(inspected)

    async def _summary(self, instance_id: str) -> dict[str, Any] | None:
        found = await self._list("containers/json", f"{INSTANCE}={instance_id}")
        return found[0] if found else None

    async def _container(self, instance_id: str) -> tuple[str, dict] | None:
        summary = await self._summary(instance_id)
        return (summary["Id"], summary["Labels"]) if summary else None

    async def destroy_instance(self, instance_id: str, grace_seconds: int = 0) -> None:
        found = await self._container(instance_id)
        if found is None:
            return
        container, labels = found
        for user in ("agent", "desktop") if grace_seconds > 0 else ():
            with suppress(base.RuntimeUnavailable):
                argv = [*base.SHELL, "kill -TERM -1"]
                await self.capture(container, argv, exec_as(labels, user))
        path = f"/containers/{container}"
        stop = f"{path}/stop?t={grace_seconds}"
        await self.engine.request("POST", stop, timeout=grace_seconds + 30)
        for _ in range(100):
            await self.engine.request("DELETE", f"{path}?force=1")
            if (await self.engine.request("GET", f"{path}/json"))[0] == 404:
                return
            await asyncio.sleep(0.05)
        raise base.RuntimeUnavailable(f"{instance_id} is still there after removal")

    async def list_instances(self) -> list[base.InstanceStatus]:
        found = await self._list("containers/json")
        paths = [f"/containers/{summary['Id']}/json" for summary in found]
        replies = [await self.engine.request("GET", path) for path in paths]
        return [_status(reply) for status, reply in replies if status == 200]

    async def stats(self, instance_id: str) -> base.Stats:
        container, _ = await self._container(instance_id) or (None, {})
        path = f"/containers/{container}/stats?stream=false&one-shot=true"
        _, found = await self.engine.request("GET", path) if container else (0, {})
        memory = (found or {}).get("memory_stats", {})
        if "usage" not in memory:
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        return base.Stats(
            cpu_seconds=found["cpu_stats"]["cpu_usage"]["total_usage"] / 1e9,
            mem_bytes=memory["usage"] - memory["stats"].get("inactive_file", 0),
            mem_limit_bytes=memory["limit"],
            pids=found["pids_stats"]["current"],
            disk_used_bytes=None,
        )

    async def suspend_instance(self, instance_id: str) -> None:
        raise base.Unsupported("suspend")

    async def _nothing(self, *_: str) -> list[Any]:
        return []

    remove_image = list_images = _nothing

    async def _start(self, container, argv, user, cwd="/", env=(), stdin=False):
        body = {"AttachStdout": True, "AttachStderr": True, "AttachStdin": stdin}
        body |= {"Cmd": argv, "Env": list(env), "User": user, "WorkingDir": cwd}
        path = f"/containers/{container}/exec"
        created, reply = await self.engine.request("POST", path, body)
        if created != 201:
            raise base.RuntimeUnavailable(f"{container} is not running")
        start = f"/exec/{reply['Id']}/start"
        return reply["Id"], *await self.engine.request("POST", start, {}, attach=True)

    async def capture(self, container: str, argv: list[str], user: str) -> None:
        _, reader, writer = await self._start(container, argv, user)
        try:
            async with asyncio.timeout(30):
                async for _ in frames(reader):
                    pass
        except TimeoutError as error:
            raise base.RuntimeUnavailable(f"{argv[0]} did not end") from error
        finally:
            writer.close()

    async def exec(self, instance_id: str, spec: base.ExecSpec) -> _Exec:
        summary = await self._summary(instance_id)
        if summary is None:
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        container = summary["Id"]
        user = exec_as(summary["Labels"], spec.user)
        token = spec.env.get(base.EXEC_TOKEN, uuid4().hex)
        labelled = summary["Labels"].get(ENV, "{}")
        machine = json.loads(labelled) if spec.user != "init" else {}
        env = machine | spec.env | {base.EXEC_TOKEN: token}
        stdin = spec.stdin is not None
        exec_id, reader, writer = await self._start(
            container, launched(spec.argv, spec.user), user, spec.cwd,
            [f"{k}={v}" for k, v in env.items()], stdin,
        )  # fmt: skip
        if stdin:
            writer.write(spec.stdin)
            writer.write_eof()
        return _Exec(self, container, user, spec, exec_id, token, reader, writer)

    async def list_foreign(self) -> list[base.ForeignInfo]:
        containers = await self._labelled("containers/json", INSTALL)
        instances = [(c["Names"][0][1:], c["Labels"]) for c in containers]
        volumes = await self._labelled("volumes", INSTALL)
        volumes = [(volume["Name"], volume["Labels"]) for volume in volumes]
        disks = [volume for volume in volumes if GIB in volume[1]]
        seals = [volume for volume in volumes if SNAPSHOT in volume[1]]
        found = ("instance", instances), ("disk", disks), ("snapshot", seals)
        return [
            base.ForeignInfo(kind, name, labels[INSTALL])
            for kind, objects in found
            for name, labels in objects
            if labels[INSTALL] != self.install_id
        ]
