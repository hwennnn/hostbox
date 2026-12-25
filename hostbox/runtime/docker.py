"""Manage machines as containers with independent persistent volumes."""

import asyncio
import base64
import contextlib
import contextvars
import io
import json
import logging
import os
import posixpath
import re
import tarfile
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from itertools import chain
from pathlib import Path
from secrets import token_hex
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from hostbox import durable
from hostbox.domain.capabilities import DOCKER, Capabilities
from hostbox.domain.types import Template
from hostbox.egress import docker as egress
from hostbox.runtime import base, uid_claims
from hostbox.runtime.disk_pool import SETTLED_SECONDS, DiskPool, used
from hostbox.runtime.docker_socket import Engine, frames
from hostbox.runtime.held_output import HeldOutput
from hostbox.runtime.uid_claims import UidBlock, configured

INSTALL, MACHINE, INSTANCE = "hostbox.install", "hostbox.machine", "hostbox.instance"
GIB, ENV = "hostbox.disk_gib", "hostbox.env"
TEMPLATE, HOLD = "hostbox.template", "hostbox.hold"
ASIDE = "-moving"  # a holder set aside while its replacement is made
PROCESS_1 = "/usr/local/bin/hostbox-init"
DESKTOP, MIN_MEM, VCPUS = "hostbox.desktop", "hostbox.min_mem_mib", "hostbox.vcpus"
UID = "hostbox.uid"
USERS = {"agent": 0, "init": 1, "desktop": 2}
HOMES = (("home", "agent", 0o755), ("desktop", "desktop", 0o700))
SNAPSHOT, SNAPSHOT_BYTES = "hostbox.snapshot", "hostbox.snapshot_bytes"
HELPER = "hostbox.helper"
MOVING = "hostbox.moving"  # the copy of a snapshot on its way into the pool
GONE = (
    "is gone from the Docker engine: another tool on this host removed it, most "
    "likely a prune of unused Docker volumes"
)
DISK_GONE = f"the machine's disk {GONE}; delete the machine, or make it from a snapshot"
PARTIAL = (
    "the engine listed volumes in part, so hostbox decides nothing from it until "
    "every volume driver answers; hostboxd's log has the engine's words"
)
SNAPSHOT_GONE = f"the snapshot's copy {GONE}; delete the snapshot: it cannot come back"
VERSION_GONE = (
    "the machine's template version {0} {1} is gone from the Docker engine: another "
    "tool on this host removed it, most likely a prune of unused Docker images; save "
    "a snapshot of the machine and create from it with --template {0}, which makes it "
    "again on that template's newest version"
)
UNREAD = (
    "cannot read which volumes the template image {0} declares ({1}), so nothing "
    "is made from it: check the engine with `docker image inspect {0}`"
)
HIDES = "the template image {0} declares VOLUME {1}, which would {2}, so no {3} runs"
REBUILD = ": build the template again without that line"
AGAIN = ": put back hostbox's own base with `sudo hostbox template build base`"
# What a machine needs on either runtime, so a template that builds for one works on
# the other: a Firecracker root boots /usr/local/bin/hostbox-agent, which reads its
# folder /etc/hostbox, and mounts what Docker's engine mounts.
NEEDED = (PROCESS_1, "/usr/local/bin/hostbox-job", "/etc/hostbox/passwd", "/etc/passwd",
          "/etc/group", "/bin/sh", "/bin/bash", "/usr/bin/bash",
          "/usr/local/bin/hostbox-agent")  # fmt: skip
OWN_MOUNTS = ("/data", "/tmp", "/run", "/run/hostbox-desktop", "/dev/shm")
MOUNTED = ("/data", "/tmp", "/run", "/dev", "/proc", "/sys")  # its or the engine's
KEPT = dict.fromkeys(MOUNTED, "a mount") | {"/etc/hostbox": "hostbox's own folder"}
VOLUMES_MOST = 16  # declared paths, each a tmpfs of up to 64 MiB
SPILL = "rw,nosuid,nodev,noexec,size=64m,nr_inodes=4096"  # guesses, as /dev/shm's
COVERED = "ro,size=4k,nr_inodes=1,noexec,nosuid,nodev"
UNCHECKED = {"Test": ["NONE"]}
SYMLINK = 1 << 27  # os.ModeSymlink, in the mode of the engine's stat of a path
STAT = "x-docker-container-path-stat:"
HOLDING = ["sleep", "2147483647"]  # one process that does nothing until it is removed
PRUNED = {"type": ["container", "image", "volume"], "event": ["prune"]}
SAID = logging.getLogger(__name__)
# Linux clears setuid, and setgid on a group-executable file, at any chown, so a
# file with either bit is given back the mode it had before its chown.
KEEP_MODE = (
    'for f; do m=$(stat -c %a "$f") && chown "$0:$0" "$f" && chmod "$m" "$f" '
    "|| exit 1; done"
)
COPY = (
    "find /to -mindepth 1 -delete && cp -a /from/. /to/ && "
    '{ [ "$1" = "$2" ] || for user in 0 1 2; do to=$(($2 + user)); '
    f"find /to -uid $(($1 + user)) \\( -type f -perm /6000 -exec sh -c '{KEEP_MODE}' "
    '"$to" {} + -o -exec chown -h "$to:$to" {} + \\) || exit 1; done; } && '
    "du -sB1 /to | cut -f1"
)
SAME = (  # every path's type, mode, and owner, a file's size, and its bytes
    'list() { cd "$1" && { find . -type d -exec stat -c "%F %a %u:%g %n" {} + && '
    'find . ! -type d -exec stat -c "%F %a %u:%g %s %N" {} + && '
    'find . -type f -exec sha256sum {} + || echo unread "$1"; } | LC_ALL=C sort | '
    'sha256sum; }; from=$(list /from) && [ "$from" = "$(list /to)" ] || '
    "{ echo the copy differs from its source; exit 1; }"
)
COPY_CAPS = ["CHOWN", "DAC_OVERRIDE", "DAC_READ_SEARCH", "FOWNER", "FSETID"]
MIN_MEM_MIB = 256
NAMED, VERSION = re.compile(r"[a-z0-9][a-z0-9_.-]*"), re.compile(r"(?:[0-9a-f]{12})?")
HELPER_SAID = 2**16
HELPER_PIDS = 64
OOM_POLLS, OOM_POLL_SECONDS = 10, 0.05
NOFILE = 65_536
IO_BPS, IO_OPS = 50 * 2**20, 1000
LOG_CAP = {"max-size": "1m", "max-file": "1", "compress": "false"}
LAYERS = ("upper", "work", "lower")
LAUNCH = ["bash", "-c", 'exec -- "$@"', "bash"]
KILL_SECONDS = 5
KILL_LOOK_SECONDS = 0.05
PROC = Path("/proc")  # the engine's host's, where hostboxd runs on it
POLICY_SECONDS = 10  # a send holds the lock every sender waits for
# A stalled helper holds its lane until its engine call times out, 30 s, and the rest
# go on, while hundreds of guests after an upgrade put 4 helpers on the engine at once.
HELPERS = 4
def pull_error(reply: bytes) -> str:
    """What the engine said last of a pull it answered in documents, as an error."""
    for line in reversed(reply.splitlines()):
        with suppress(ValueError):
            if isinstance(said := json.loads(line), dict):
                return str(said.get("error") or said.get("message") or "")[:200]
    return ""


REBUILD_AFTER = 10  # seconds a failed proxy build answers for, under one 15 s pass
# A listing renews the guests' leases, so it waits on no build of the proxy image.
LISTING = contextvars.ContextVar("listing", default=False)
UNBUILT = "{}: the allowlist machines keep running with no egress until a later pass \
builds it"
PROXY = ""  # an exec in the proxy runs as the proxy's own user
SENT = "sent the proxy %s its policy, %d machine network(s), %s after it started at \
%s, on try %d"
BUNDLE, TRUST = base.BUNDLE, base.TRUST
NO_USERS = "the guest's process 1 wrote no users in 10 s"
# Process 1 makes /run/hostbox once it has written the users /etc/passwd links to.
USERS_SECONDS, LISTED_USERS_SECONDS, USERS_LOOKS = 10, 2, 8
SETTLED = "for _ in $(seq 200); do [ -d /run/hostbox ] && break; sleep 0.05; done"
USERS_THERE = "[ -d /run/hostbox ] || { echo process 1 wrote no users >&2; exit 1; }"
USERS_WRITTEN = f"{SETTLED}; {USERS_THERE}"
WRITE_BUNDLE = (
    f"{USERS_WRITTEN}; "
    f"{{ cat /etc/ssl/certs/ca-certificates.crt 2>/dev/null; cat; }} > {BUNDLE}"
)


def launched(argv: list[str], user: str) -> list[str]:
    return argv if user == "init" or argv[0] == "bash" else [*LAUNCH, *argv]


def disk_volumes(machine_id: str, layers: tuple[str, ...] = LAYERS) -> list[str]:
    made = [f"hostbox-{layer}-{machine_id}" for layer in layers]
    return [*made, f"hostbox-disk-{machine_id}"]


def prunable(volume: dict[str, Any] | None) -> bool:
    """The engine's prune never takes a volume made with options, by design."""
    return volume is not None and not volume.get("Options")


def snapshot_volumes(snapshot_id: str) -> tuple[str, str]:
    """A volume has no rename: the empty seal, made last, says the copy is whole."""
    return f"hostbox-copy-{snapshot_id}", f"hostbox-snapshot-{snapshot_id}"


def moving_volumes(snapshot_id: str) -> tuple[str, str]:
    return f"hostbox-moving-{snapshot_id}", f"hostbox-moved-{snapshot_id}"


def disk_options(upper: str, work: str, lower: str) -> dict[str, str]:
    layers = f"lowerdir={lower},upperdir={upper},workdir={work}"
    return {"type": "overlay", "device": "overlay", "o": f"{layers},nosuid,nodev"}


def _snapshot_info(seal: dict[str, Any], found: dict[str, Any]) -> base.SnapshotInfo:
    """Whole while its copy is there, and on a pool its folder too, which still
    holds the copy's bytes when the copy's volume is gone; a seal holds none."""
    id, size = seal["Labels"][SNAPSHOT], int(seal["Labels"][SNAPSHOT_BYTES])
    moving, moved = moving_volumes(id)
    copy = moving if seal["Name"] == moved else snapshot_volumes(id)[0]
    device = (seal.get("Options") or {}).get("device")
    if device and not Path(device).parent.is_dir():
        said = f"cannot see {Path(device).parent}: is the disk pool mounted?"
        raise base.RuntimeUnavailable(said)
    held = Path(device).is_dir() if device else copy in found
    whole = held and copy in found
    return base.SnapshotInfo(id, size * held, whole)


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


def clean(path: str) -> str:
    """As the engine cleans a mount's path, so a cover lands where its volume would."""
    return "/" + posixpath.normpath(path).lstrip("/")


def within(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip("/") + "/")


def unfit(path: str) -> str | None:
    """Why a cover at a declared path would hide what a machine needs, or None."""
    path, lost = clean(path), ", so what is written there would not last"
    hidden = [f"hide {f}, which a machine needs" for f in NEEDED if within(f, path)]
    on = [f"be {'on' if path == m else 'under'} {m}, {what}{lost * (m == '/data')}"
          for m, what in KEPT.items() if within(path, m)]  # fmt: skip
    return None if path in OWN_MOUNTS else next(iter(hidden + on), None)


class Unwalked(Exception):
    """The engine did not say what is at a declared path, so no link is ruled out."""


async def linked(engine: Engine, container: str, paths: Iterable[str]) -> tuple | None:
    """As the export tools walk a root, the first path a part of which is a link in a
    container's tree, never started, which the engine would mount through: the path,
    that part, what the link says, and where the engine resolves it."""
    held, _ = await engine.request("GET", f"/containers/{container}/json")
    if held != 200:  # another engine's container: its 404s would read as no path
        raise Unwalked(f"this engine has no container {container} ({held})")
    for path in map(clean, paths):
        at = ""
        for part in path.strip("/").split("/"):
            at += f"/{part}"
            archive = f"/containers/{container}/archive?path={quote(at)}"
            found, (head, _) = await engine.request("HEAD", archive, bare=True)
            said = [line.split(":", 1)[1] for line in head.splitlines()
                    if line.lower().startswith(STAT)]  # fmt: skip
            if found == 404:
                continue  # nothing there, which the mount makes
            try:
                stat = json.loads(base64.b64decode(said[0]))
                link = found == 200 and stat["mode"] & SYMLINK
            except (IndexError, KeyError, TypeError, ValueError) as error:
                raise Unwalked(f"the engine did not say what {at} is") from error
            if found != 200:
                raise Unwalked(f"the engine answered {found} for {at}")
            if not link:
                continue  # a folder
            _, (_, tree) = await engine.request("GET", archive, bare=True)
            with tarfile.open(fileobj=io.BytesIO(tree)) as one:
                return path, at, one.next().linkname, stat.get("linkTarget") or "?"
    return None


def cover(body: dict[str, Any], declared: Iterable[str], options: str) -> dict:
    """A tmpfs at each path the image declares a volume at, but where the body
    mounts already, is what stops the engine making a volume there, and no
    healthcheck of the image's runs."""
    host = body["HostConfig"]
    tmpfs = host.get("Tmpfs") or {}
    taken = {m["Target"] for m in host.get("Mounts") or []} | set(tmpfs)
    paths = {clean(path) for path in declared}
    covers = {path: options for path in sorted(paths - taken)}
    host = host | {"Tmpfs": tmpfs | covers}
    return body | {"Healthcheck": UNCHECKED, "HostConfig": host}


def create_body(
    spec: base.InstanceSpec,
    uid: int,
    cgroup_parent: str | None = None,
    device: str | None = None,
    network: tuple[str, str, str, dict[str, str]] | None = None,
    declared: Iterable[str] = (),
) -> dict[str, Any]:
    """`network` is a machine network's name, the proxy's address, the guest's,
    and its secrets' placeholders. A guest with one also trusts the bundle.
    `declared` is the image's volumes, each a bounded tmpfs that does not last."""
    disk = f"hostbox-disk-{spec.machine_id}"
    joined: dict[str, Any] = {}
    chosen = network[3] if network else {}
    own = chosen | (dict.fromkeys(TRUST, BUNDLE) if chosen else {})
    if network:
        name, proxy, guest, _ = network
        own |= dict.fromkeys(base.PROXY_SET, f"http://{proxy}:{egress.PORT}")
        joined = {
            "Env": [f"{name}={value}" for name, value in own.items()],
            "NetworkingConfig": {
                "EndpointsConfig": {name: {"IPAMConfig": {"IPv4Address": guest}}}
            },
        }
    init, desktop = uid + USERS["init"], uid + USERS["desktop"]
    parent = {"CgroupParent": cgroup_parent} if cgroup_parent else {}
    limits = io_limits(device) if device else {}
    return cover({
        "Image": spec.template_digest,
        "Entrypoint": ["/usr/local/bin/hostbox-init"],
        "User": run_as(uid, "init"),
        "StopSignal": "SIGTERM",
        "Labels": {
            ENV: json.dumps({k: v for k, v in spec.env.items() if k not in own}),
            INSTALL: spec.install_id,
            MACHINE: spec.machine_id,
            INSTANCE: spec.instance_id,
            "hostbox.run": spec.run,
            UID: str(uid),
        },
        "HostConfig": {
            "NetworkMode": network[0] if network else "none",
            "ReadonlyRootfs": True,
            "Tmpfs": {
                "/tmp": "rw,exec,nosuid,nodev,size=256m,nr_inodes=65536",
                "/run": "rw,nosuid,nodev,noexec,size=16m,nr_inodes=4096,"
                f"uid={init},gid={init},mode=0755",
                "/run/hostbox-desktop": "rw,nosuid,nodev,noexec,size=1m,nr_inodes=64,"
                f"uid={desktop},gid={desktop},mode=0700",
                "/dev/shm": "rw,nosuid,nodev,noexec,size=64m,nr_inodes=4096",
            },
            "Mounts": [{"Type": "volume", "Source": disk, "Target": "/data"}],
            "CapDrop": ["ALL"],
            "SecurityOpt": ["no-new-privileges"],
            "Memory": spec.mem_mib * 2**20,
            "MemorySwap": spec.mem_mib * 2**20,
            "NanoCpus": spec.vcpus * 10**9,
            "PidsLimit": 512,
            "OomScoreAdj": base.GUEST_OOM_SCORE_ADJ,
            "Ulimits": [{"Name": "nofile", "Soft": NOFILE, "Hard": NOFILE}],
            "LogConfig": {"Type": "local", "Config": LOG_CAP},
            **parent,
            **limits,
        },
        **joined,
    }, declared, SPILL)


def copy_body(
    image: str,
    source: str,
    target: str,
    install_id: str,
    cgroup_parent: str | None,
    uids: tuple[int, int],
    sh: str = COPY,
    declared: Iterable[str] = (),
) -> dict[str, Any]:
    parent = {"CgroupParent": cgroup_parent} if cgroup_parent else {}
    mounts = [
        {"Type": "volume", "Source": source, "Target": "/from", "ReadOnly": True},
        {"Type": "volume", "Source": target, "Target": "/to", "ReadOnly": sh == SAME},
    ]
    return cover({
        "Image": image, "User": "0",
        "Entrypoint": ["/bin/sh", "-c", sh, "copy", *map(str, uids)],
        "Labels": {HELPER: install_id},
        "HostConfig": {
            "NetworkMode": "none", "ReadonlyRootfs": True, "Mounts": mounts,
            "CapDrop": ["ALL"], "CapAdd": COPY_CAPS,
            "SecurityOpt": ["no-new-privileges"],
            "Memory": MIN_MEM_MIB * 2**20, "MemorySwap": MIN_MEM_MIB * 2**20,
            "PidsLimit": HELPER_PIDS, **parent,
        },
    }, declared, COVERED)  # fmt: skip


@contextlib.contextmanager
def _owned_stream(writer, kind):
    """Close before releasing the sender lock or retrying a watcher."""
    try:
        yield
    except BaseException as primary:
        try:
            writer.close()
        except Exception:
            primary.add_note(f"Docker {kind} stream close also failed")
        raise
    else:
        writer.close()


async def helper_said(reader: asyncio.StreamReader) -> bytes:
    """The last 64 KiB a helper wrote: the size it ends with, or why it failed."""
    kept = b""
    async for _, data in frames(reader):
        kept = (kept + data)[-HELPER_SAID:]
    return kept


async def proxy_said(reader: asyncio.StreamReader, tag: str) -> dict:
    """The proxy's answer to the line sent with `tag`. A line before it answers
    another sender, or what a send cut short left on the proxy's stdin."""
    kept = b""
    async for _, data in frames(reader):
        *lines, kept = (kept + data).split(b"\n")
        for line in lines:
            with suppress(ValueError, AttributeError):
                if (said := json.loads(line)).get("id") == tag:
                    return said
    return {}


def _links_to(link: Path, owner: str) -> bool:
    try:
        return os.readlink(link) == owner
    except OSError:
        return False


def _started(inspected: dict[str, Any] | None) -> str | None:
    """A process's start time names it: a restart is a new one."""
    return ((inspected or {}).get("State") or {}).get("StartedAt")


def _made(proxy: dict[str, Any]) -> tuple[str, str]:
    return proxy["Config"]["Image"], proxy["Config"].get("User")


def _since(started: str | None) -> str:
    """How long ago a start the engine reported was, for a log line."""
    try:
        gone = datetime.now(UTC) - datetime.fromisoformat(started or "")
    except (ValueError, TypeError):
        return "a time not known"
    return f"{gone.total_seconds():.2f} s"


def _status(inspected: dict[str, Any]) -> base.InstanceStatus:
    state, labels = inspected["State"], inspected["Config"]["Labels"]
    phase = {"running": "ready", "created": "starting"}.get(state["Status"], "exited")
    signalled = "oom" if state["OOMKilled"] else "killed"
    ended = signalled if state["ExitCode"] == 137 else "exited"
    reason = ended if phase == "exited" else None
    begun = datetime.fromisoformat(state["StartedAt"])
    return base.InstanceStatus(labels[INSTANCE], labels[MACHINE], phase, reason, begun)


class _Unbuilt(base.RuntimeUnavailable):
    """No proxy image, so no helper ran: the guest is not proven to keep anything."""


class _Turn(asyncio.Lock):
    """A guest's isolation lock, and how many tasks hold it or wait for it."""

    users = 0


class _Exec(HeldOutput):
    def __init__(self, runtime, container, user, spec, exec_id, token, reader, writer):
        super().__init__()
        self.runtime, self.container, self.user = runtime, container, user
        self.exec_id, self.token = exec_id, token
        self.killed, self.seen = False, {}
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
            self.seen = inspected if found == 200 else {}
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
            self.runtime.keep(self.token)
            return base.ExitStatus(124, None, True, False)
        request = self.runtime.engine.request
        found, inspected = await request("GET", f"/exec/{self.exec_id}/json")
        code = inspected["ExitCode"] if found == 200 else None
        if found != 200 or not inspected.get("Running"):
            self.runtime.keep(self.token)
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

    async def over(self) -> bool:
        """The engine's word that the command has ended, or its guest has."""
        request = self.runtime.engine.request
        found, inspected = await request("GET", f"/exec/{self.exec_id}/json")
        if found != 200 or inspected.get("ExitCode") is not None:
            return True
        self.seen = inspected
        guest = await self.guest()
        return guest is None or not guest["State"]["Running"]

    async def leader(self) -> list[str]:
        """The command's pid in its guest, which leads its process group though every
        process of it has dropped the token: the host's /proc names it, read while
        the engine says the exec runs as that pid, before and after. None elsewhere."""
        request = self.runtime.engine.request
        pid = self.seen.get("Pid") if self.seen.get("Running") else None
        with suppress(base.RuntimeUnavailable, OSError, StopIteration):
            if not pid:
                return []
            lines = (PROC / str(pid) / "status").read_text().splitlines()
            nspid = next(line.split()[1:] for line in lines if line[:6] == "NSpid:")
            found, inspected = await request("GET", f"/exec/{self.exec_id}/json")
            held = found == 200 and inspected.get("Running")
            if held and inspected.get("Pid") == pid and len(nspid) > 1:
                return nspid[-1:]
        return []

    async def kill(self) -> None:
        """The engine answers a start before the command has its token, so a kill
        that finds nothing looks again until the engine says the command ended."""
        self.killed = True
        leader: list[str] = []
        try:
            async with asyncio.timeout(KILL_SECONDS):  # an engine that stalls too
                while True:
                    leader = leader or await self.leader()
                    argv = base.kill_by_token(self.token, *leader)
                    with suppress(base.RuntimeUnavailable):
                        await self.runtime.capture(self.container, argv, self.user)
                    with suppress(base.RuntimeUnavailable):
                        if await self.over():
                            return
                    await asyncio.sleep(KILL_LOOK_SECONDS)
        except TimeoutError:
            said = f"exec {self.exec_id} still runs {KILL_SECONDS} s after its kill"
            raise base.RuntimeUnavailable(said) from None


def _moves(container: dict[str, Any]) -> bool:
    """A disk's or a snapshot's holder of an install: what a removal makes again."""
    labels, name = container["Labels"], container["Names"][0]
    kept = INSTALL in labels and labels.get(HOLD) in ("disk", "snapshot", "volumes")
    return kept and name.startswith("/hostbox-keep-")


def _mounted(container: dict[str, Any]) -> set[str]:
    return {m.get("Name") for m in container.get("Mounts") or []
            if m.get("Destination") == f"/{m.get('Name')}"}  # fmt: skip


def _unlabelled(container: dict[str, Any]) -> bool:
    """A version's holder that names no install, which any such install may share,
    so hostbox never removes it."""
    labels = container["Labels"]
    named = container["Names"][0].startswith("/hostbox-hold-")
    return INSTALL not in labels and HOLD in labels and named


def _whole(labels: dict[str, str], name: str, unset: int) -> int | None:
    text = labels.get(name, str(unset))
    if not text.isascii() or not text.isdecimal():
        return None
    try:
        value = int(text)
    except ValueError:  # Decimal strings can exceed Python's integer digit limit.
        return None
    return value if value >= unset else None


class DockerRuntime:
    """Manage guest containers and persistent volumes through the Docker API."""

    kind = "docker"
    templates_in_data = False

    def __init__(
        self,
        install_id: str,
        engine: Engine | None = None,
        cgroup_parent: str | None = None,
        pool: DiskPool | None = None,
        grant: Callable[[str], dict | None] = lambda name: None,
        authority: Path | None = None,
        allowed: Callable[[], dict[str, list[str]]] | None = None,
        holding: Callable[[str], bool] | None = None,
        uids: UidBlock | None = None,
        made: Callable[[], contextlib.AbstractContextManager[set[str]]] | None = None,
        before: frozenset[str] = frozenset(),
        named: Callable[[], set[tuple[str, str]]] = set,
        execs: Path | None = None,
        proxy_built: Callable[[str, list[str] | None, list[str]], None] | None = None,
        proxy_pulled: Callable[[str], None] | None = None,
    ) -> None:
        """`grant` reads a secret as the proxy takes it, `authority` is the file
        that keeps the install's certificate authority, and `allowed` reads a
        machine's hosts as they are now, for every machine with an allowlist.
        With no `allowed`, a running guest's hosts cannot change. `holding` says
        which template ids get holders, and with none no holder is made or removed.
        `made` holds builds off and reads what this install built, all it removes.
        A version in `before` was on the engine before this install, and is held
        only while `named` says a machine or snapshot names it. `execs` keeps each
        exec's engine id under its token, for a later hostboxd to ask after.
        `proxy_built` records the proxy image this hostboxd builds, for the purge,
        and `proxy_pulled` the base it pulls for that build."""
        self.install_id, self.holding, self.made = install_id, holding, made
        self.proxy_built, self.proxy_noted = proxy_built, False
        self.proxy_pulled = proxy_pulled
        self.unbuilt = (0.0, "")  # until when a failed build answers, and its words
        self.execs = execs
        self.before, self.named = before, named
        self.uids = uids or configured({})
        self.grant, self.authority, self.allowed = grant, authority, allowed
        self.ca: dict[str, str] | None = None
        self.engine = engine or Engine()
        self.cgroup_parent = cgroup_parent
        self.pool = pool
        self.picking_uid = asyncio.Lock()
        self.held_uids: set[int] = set()
        self._copying: set[str] = set()
        self._moves: dict[str, asyncio.Event] = {}
        self._reading: Counter[str] = Counter()
        self._declared: dict[str, tuple[str, ...]] = {}
        self.picking_network, self.sending = asyncio.Lock(), asyncio.Lock()
        self.building, self.keeping = asyncio.Lock(), asyncio.Lock()
        self.rebuild: asyncio.Task[None] | None = None  # a listing's build, behind it
        self.newest: str | None = None
        self.put_back, self._held_last = 0, {"templates": set(), "volumes": set()}
        self._unheld = ""  # why the pass last could not make the volumes' holder
        self.prunes, self._woken = 0, set[asyncio.Event]()
        self.older_holders: list[str] = []  # names no install, as of the last pass
        self.proxy = f"{egress.NAME}-{install_id}"
        self.egress_owner, self.proxy_uid = f"{install_id}/egress", None
        self.sent: tuple[str | None, bytes] = (None, b"")
        self.isolated: dict[str, str] = {}
        self.walled: dict[str, str] = {}  # the guest each instance's helper ran in
        self.trusted: dict[str, str | None] = {}
        self.users_seen: dict[str, str | None] = {}  # guests whose users were seen
        self.isolating: dict[str, _Turn] = {}
        self._pumps: set[asyncio.Task] = set()

    def capabilities(self) -> Capabilities:
        return replace(DOCKER, disk_limit=self.pool is not None)

    async def version(self) -> str:
        return (await self.engine.request("GET", "/version"))[1]["Version"]

    async def list_templates(self) -> list[Template]:
        """Every version still tagged as `hostbox template build` tags it, oldest
        first and the one tagged `latest` last, so a create by id alone gets it."""
        found = []  # an untagged image is no template, and the engine reads each
        for image in await self._labelled("images/json", TEMPLATE, every=False):
            if (made := self._template(image)) is not None:
                found.append(((made[0], image.get("Created", 0)), made[1]))
        listed = [template for _, template in sorted(found, key=lambda x: x[0])]
        bases = [t for t in listed if t.id == "base"]
        self.newest = (bases or listed)[-1].digest if listed else None
        return listed

    def _template(self, image: dict[str, Any]) -> tuple[bool, Template] | None:
        """The version an image is, and whether it is tagged `latest`, or None for an
        image the listing leaves out."""
        # The engine lists an image an import or a removal is part way through
        # under the filter, with no labels: it is no template.
        if TEMPLATE not in (labels := image.get("Labels") or {}):
            return None
        id, version = labels[TEMPLATE], image["Id"][7:19]
        tags = image["RepoTags"] or ()
        repo = f"hostbox-template-{id}"
        latest = f"{repo}:latest" in tags
        hosts = egress.listed(labels.get(egress.HOSTS, "[]"))
        mem = _whole(labels, MIN_MEM, MIN_MEM_MIB)
        vcpus = _whole(labels, VCPUS, 1)
        if hosts is None or mem is None or vcpus is None:
            return None
        if not latest and f"{repo}:{version}" not in tags:
            return None
        return latest, Template(
            id=id, version=version, digest=image["Id"],
            desktop=labels.get(DESKTOP) == "true",
            min_mem_mib=mem, egress_hosts=hosts, vcpus=vcpus,
            bytes=size if isinstance(size := image.get("Size"), int) else None,
            before_install=image["Id"] in self.before,
        )  # fmt: skip

    async def find_template(self, template_id: str, version: str) -> Template | None:
        """The version its own tag names, `latest` for none, in one inspect, where
        the listing would list that image as this version; else None, and the
        listing decides."""
        if not (NAMED.fullmatch(template_id) and VERSION.fullmatch(version)):
            return None
        tag = f"hostbox-template-{template_id}:{version or 'latest'}"
        found, image = await self.engine.request("GET", f"/images/{quote(tag)}/json")
        if found != 200 or tag not in (image.get("RepoTags") or ()):
            return None
        labels = (image.get("Config") or {}).get("Labels")
        made = self._template(image | {"Labels": labels})
        if made is None or made[1].id != template_id:
            return None
        return made[1] if version in ("", made[1].version) else None

    async def remove_template(self, template_id: str, digest: str) -> int:
        """Only the version's own tag and its holders are hostbox's to remove: a tag
        or a container of another's keeps the image, and the log names it."""
        if template_id == "base":
            raise ValueError("base is removed only by an upgrade")
        try:
            with self.made() if self.made else contextlib.nullcontext() as made:
                return await self._unversion(template_id, digest, made)
        except BlockingIOError:
            raise base.RuntimeUnavailable("a template build is tagging") from None

    async def _unversion(self, template_id: str, digest: str, made: Any) -> int:
        repo, version = f"hostbox-template-{template_id}", digest[7:19]
        own, image = f"{repo}:{version}", await self._image(digest)
        tags, labels = image.get("RepoTags") or [], image.get("Labels") or {}
        if (
            labels.get(TEMPLATE) != template_id
            or own not in tags
            or (
                f"{repo}:latest" in tags  # the version a create by id alone gets
            )
        ):
            return 0
        if made is not None and digest not in made:
            raise base.RuntimeUnavailable(f"{own} is not an image this install built")
        size = await self._layers()
        query = quote(json.dumps({"ancestor": [digest]}))
        path = f"/containers/json?all=1&filters={query}"
        # The engine's ancestor filter also gives containers on images built from it.
        users = [{**c, "Labels": c.get("Labels") or {}} for c in
                 (await self.engine.request("GET", path))[1]
                 if c.get("ImageID") == digest]  # fmt: skip
        if any(c["Labels"].get(INSTALL, self.install_id) != self.install_id
               for c in users):  # fmt: skip
            raise base.RuntimeUnavailable(f"another install's container uses {own}")
        name = self._holder(template_id, version)  # no other tool removed it
        mine = {INSTALL: self.install_id, HOLD: template_id}.items()
        holders = [c for c in users if c["Names"] == [f"/{name}"]
                   and mine <= c["Labels"].items()]  # fmt: skip
        if legacy := [c["Names"][0][1:] for c in users if _unlabelled(c)]:
            raise base.RuntimeUnavailable(
                f"{legacy[0]}, an older release's holder, which names no install, "
                f"uses {own}; if no other install needs it: docker rm {legacy[0]}"
            )
        if [c for c in users if HOLD in c["Labels"] and c not in holders and (INSTALL
                not in c["Labels"] or c["Names"][0].endswith(ASIDE))]:  # fmt: skip
            raise base.RuntimeUnavailable(f"a holder hostbox cannot move uses {own}")
        ours = holders + [c for c in users if _moves(c)]
        kept = sorted(set(tags) - {own}) + [c["Names"][0][1:] for c in users
                                            if c not in ours]  # fmt: skip
        if kept:
            # No untag by name: a tag moved since the checks would send it elsewhere.
            logging.warning("kept %s: its image also serves %s", own, ", ".join(kept))
            raise base.RuntimeUnavailable(f"{own} stays: its image serves {kept[0]}")
        await self._move_holders(users, digest)
        self._held_last["templates"].discard(name)
        for c in holders:
            await self.engine.request("DELETE", f"/containers/{c['Id']}?v=1&force=1")
        # By id, with no force: the one removal no moved tag sends to another image,
        # and the engine refuses it for a tag or a container that came since.
        found, said = await self.engine.request("DELETE", f"/images/{digest}")
        if found != 200:
            said = said.get("message", said) if isinstance(said, dict) else said
            raise base.RuntimeUnavailable(f"the engine kept {own}: {said}")
        return await self._freed(size)

    async def _move_holders(self, users: list[dict[str, Any]], digest: str) -> list:
        """The holder of disks and snapshots on the version runs on another first."""
        if moved := [c for c in users if _moves(c)]:
            await self.hold_volumes(avoid=digest)
            left = {c["Id"] for c in await self._list("containers/json", HOLD)}
            if left & {c["Id"] for c in moved}:
                name = moved[0]["Names"][0][1:]
                raise base.RuntimeUnavailable(f"cannot make {name} again elsewhere")
        return moved

    async def _layers(self) -> int | None:
        """What image layers take in all: a removal gave back the fall in it."""
        found, df = await self.engine.request("GET", "/system/df?type=image")
        size = df.get("LayersSize") if found == 200 else None
        return size if isinstance(size, int) else None

    async def _freed(self, before: int | None) -> int:
        after = await self._layers()
        return 0 if before is None or after is None else max(before - after, 0)

    async def _image(self, digest: str) -> dict[str, Any]:
        found, image = await self.engine.request("GET", f"/images/{digest}/json")
        tags = {"Id": image.get("Id"), "RepoTags": image.get("RepoTags")}
        return tags | (image.get("Config") or {}) if found == 200 else {}

    async def declared(self, digest: str) -> tuple[str, ...] | None:
        """The volumes an image declares, read once: an image id names one config.
        None for an image the engine does not have."""
        if (known := self._declared.get(digest)) is not None:
            return known
        found, said = await self.engine.request("GET", f"/images/{quote(digest)}/json")
        if found == 404:
            return None
        config = said.get("Config") if found == 200 and isinstance(said, dict) else 0
        volumes = (config or {}).get("Volumes") if isinstance(config, dict) else 0
        if not isinstance(volumes, dict | None) or any(
            not isinstance(path, str) or not path.startswith("/")
            for path in volumes or {}
        ):
            why = f"Config.Volumes {volumes!r}" if found == 200 else f"answer {found}"
            raise base.RuntimeUnavailable(UNREAD.format(digest, why))
        self._declared[digest] = tuple(volumes or {})
        return self._declared[digest]

    async def plain(self, image: str, mounts: list[str], step: str) -> tuple[str, ...]:
        """Never an image with a volume on, under, or over a path a helper or holder
        mounts: its cover would hide part of the tree."""
        declared = await self.declared(image) or ()
        for path in declared:
            if any(within(clean(path), m) or within(m, clean(path)) for m in mounts):
                what = f"hide part of {', '.join(mounts)}"
                raise base.HostRefused(HIDES.format(image, path, what, step) + AGAIN)
        return declared

    async def hold_templates(self) -> None:
        """Gives each listed version a holder, and removes a holder whose version is
        not listed. Two listings when nothing changed."""
        if self.holding is None:
            return
        listed = await self._held_templates()
        holders = await self._labelled("containers/json", HOLD)
        older = (c["Names"][0][1:] for c in holders if _unlabelled(c))
        self.older_holders = sorted(older)
        mine = f"/{self._holder('')[:-1]}"
        held = {
            c["Names"][0][1:]: c
            for c in holders
            if c["Labels"].get(INSTALL) == self.install_id
            and c["Names"][0].startswith(mine) and self.holding(c["Labels"][HOLD])
        }  # fmt: skip
        other = {n for n, c in held.items() if c.get("Command") != " ".join(HOLDING)}
        kept = {n for n, c in held.items() if n not in listed and n not in other
                and await self._retag(n, c)}  # fmt: skip
        if kept:
            listed = await self._held_templates()
        gone = held.keys() - listed.keys() - kept
        # Read again, with no wait before the removal: a create may have named one.
        named = {self._holder(i, v) for i, v in self.named()}
        for name in gone - named | other & listed.keys():
            path = f"/containers/{held.pop(name)['Id']}?v=1&force=1"
            await self.engine.request("DELETE", path)
        self._missed("templates", listed, listed.keys() - held.keys() - other)
        for name in listed.keys() - held.keys():
            if await self._hold(name, listed[name]):
                held[name] = {"State": "created"}
        # What a machine or a snapshot names, and what a create gets, runs: a prune
        # of stopped containers takes any other holder, and its image with it.
        newest = set({t.id: name for name, t in listed.items()}.values())
        def needed() -> set[str]:  # read from the store right at each stop
            return newest | {self._holder(i, v) for i, v in self.named()}
        wanted, stopped = named | newest, []
        for name, c in held.items():
            running = c.get("State") == "running"
            if name not in listed or (name in wanted) == running:
                continue
            if running and name in needed():
                continue  # a create named it since the pass began
            if await self._run_holder(name, "start" if not running else "stop"):
                stopped += [name] if running else []
        for name in set(stopped) & needed():  # named while the stop was answered
            await self._run_holder(name, "start")

    async def _run_holder(self, name: str, verb: str) -> bool:
        try:  # an image with no `sleep` keeps a stopped holder
            await self.engine.request("POST", f"/containers/{name}/{verb}")
        except base.RuntimeUnavailable as why:
            logging.warning("cannot %s holder %s: %s", verb, name, why)
            return False
        return True

    def _holder(self, template_id: str, version: str = "") -> str:
        return f"hostbox-hold-{self.install_id}-{template_id}-{version}"

    def _missed(self, kind: str, wanted: Iterable[str], missing: set[str]) -> None:
        """A holder there at the last pass and gone now: another tool removed it."""
        self.put_back += len(self._held_last[kind] & missing)
        self._held_last[kind] = set(wanted)

    async def _held_templates(self) -> dict[str, Template]:
        listed, held = await self.list_templates(), self.holding or (lambda _: False)
        named = self.named() if any(t.before_install for t in listed) else set()
        return {
            self._holder(t.id, t.version): t for t in listed if held(t.id)
            and (not t.before_install or (t.id, t.version) in named)
        }  # fmt: skip

    async def _retag(self, name: str, holder: dict[str, Any]) -> bool:
        """A holder is the lasting record of its version, by its name, `hostbox.hold`
        and image id: while the image is there, a pruned tag comes back."""
        digest, template_id = holder.get("ImageID") or "", holder["Labels"][HOLD]
        version = digest[7:19]
        before = digest in self.before and (template_id, version) not in self.named()
        if before or name != self._holder(template_id, version):
            return False
        image = await self._image(digest)
        if (image.get("Labels") or {}).get(TEMPLATE) != template_id:
            return False  # the image is gone: so is the version
        path = f"/images/{digest}/tag?repo=hostbox-template-{template_id}&tag={version}"
        self.put_back += 1
        if (await self.engine.request("POST", path))[0] != 201:
            logging.warning("cannot tag %s again for %s", digest, name)
        return True

    async def _hold(self, name: str, template: Template) -> bool:
        """A version listed by `latest` alone has no tag of its own: then its id.
        Nothing the image declares runs or is written: a read-only tmpfs of 4 KiB
        covers each of its volumes, which the engine would make writable."""
        own = f"hostbox-template-{template.id}:{template.version}"
        labels = {INSTALL: self.install_id, HOLD: template.id}
        for image in (own, template.digest):
            inspect = f"/images/{quote(image)}/json"
            found, said = await self.engine.request("GET", inspect)
            if found == 404:
                continue
            seen = found == 200 and isinstance(said, dict)
            volumes = (said.get("Config") or {}).get("Volumes") if seen else 0
            if not isinstance(volumes, dict | None):
                logging.warning("cannot hold %s: %s %s", name, found, said)
                return False
            covered = "ro,size=4k,nr_inodes=1,noexec,nosuid,nodev"
            walled = {
                "NetworkMode": "none", "CapDrop": ["ALL"], "ReadonlyRootfs": True,
                "SecurityOpt": ["no-new-privileges"], "Memory": 16 * 2**20,
                "MemorySwap": 16 * 2**20, "PidsLimit": 8, "CpuShares": 2,
                "IpcMode": "none", "Init": False,
                "Tmpfs": dict.fromkeys(sorted(volumes or {}), covered),
                "RestartPolicy": {"Name": "unless-stopped"},
                "LogConfig": {"Type": "none"}, "CgroupParent": self.cgroup_parent or "",
            }  # fmt: skip
            body = {
                "Image": image, "Entrypoint": HOLDING, "User": "65534:65534",
                "WorkingDir": "/", "StopSignal": "SIGKILL", "Labels": labels,
                "Healthcheck": {"Test": ["NONE"]}, "HostConfig": walled,
            }  # fmt: skip
            path = f"/containers/create?name={quote(name)}"
            status, said = await self.engine.request("POST", path, body)
            if status == 201:
                return True
            if status != 404:  # 409: a container that is no holder has its name.
                logging.warning("cannot hold %s: %s %s", name, status, said)
                return False
        logging.warning("cannot hold %s: the engine has no image %s", name, own)
        return False

    async def watch_prunes(self, again: float = 15) -> None:
        """Counts each prune the engine reports, which only another tool runs, and
        wakes the holders' passes at a prune of containers."""
        path, kinds = f"/events?filters={quote(json.dumps(PRUNED))}", PRUNED["type"]
        while True:
            try:
                reader, writer = await self.engine.request("GET", path, stream=True)
                with _owned_stream(writer, "event"):
                    while line := await reader.readline():
                        if (event := json.loads(line)).get("Type") not in kinds:
                            continue
                        self.prunes += 1
                        logging.warning("the engine reports a prune of %ss",
                                        event.get("Type"))  # fmt: skip
                        if event.get("Type") == "container":
                            for woken in self._woken:
                                woken.set()
            except (base.RuntimeUnavailable, OSError, ValueError) as why:
                logging.warning("cannot watch the engine for prunes: %s", why)
            await asyncio.sleep(again)

    async def until_pruned(self, seconds: float) -> None:
        """A wait of the holders' passes that a prune of containers cuts short."""
        woken = asyncio.Event()
        self._woken.add(woken)
        try:
            with suppress(TimeoutError):
                await asyncio.wait_for(woken.wait(), seconds)
        finally:
            self._woken.discard(woken)

    async def hold_volumes(self, drop: Iterable = (), avoid="", locked=False, new=()):
        """One running holder, on any image but `avoid`, over each volume a prune
        could take but `drop`; a new one runs before any other goes. It raises when
        `new` is not held, and when the old holder must go for `drop` but stays."""
        async with contextlib.nullcontext() if locked else self.keeping:
            held = [c for c in await self._list("containers/json", HOLD)
                    if c["Names"][0].startswith("/hostbox-keep-")]  # fmt: skip
            volumes = {v["Name"]: v for v in await self._list("volumes")}
            wanted: set[str] = set()
            for labels in (v["Labels"] for v in volumes.values()):
                if GIB in labels:
                    parts = self._volumes(labels[MACHINE])
                elif SNAPSHOT in labels:
                    parts = list(snapshot_volumes(labels[SNAPSHOT]))
                else:
                    continue
                wanted |= {p for p in parts if prunable(volumes.get(p))} - set(drop)
            if gone := set(new) - wanted:
                raise base.RuntimeUnavailable(f"{', '.join(sorted(gone))} {GONE}")
            running = [c for c in held if c.get("State") == "running"]
            keep = next((c["Id"] for c in running if c.get("ImageID") != avoid
                         and _mounted(c) == wanted), None)  # fmt: skip
            if wanted and not keep:
                try:
                    keep = await self._keep(wanted, avoid)
                except base.RuntimeUnavailable as why:
                    if new or set(drop) & {v for c in held for v in _mounted(c)}:
                        raise
                    if self._unheld != str(why):  # the pass tries again, said once
                        logging.warning("%s", why)
                    self._unheld = str(why)
                    return
                # Checked once it runs: the engine made again any it mounts that went.
                listed = {v["Name"] for v in await self._list("volumes")}
                if remade := wanted - listed:
                    path = f"/containers/{keep}?v=1&force=1"
                    await self.engine.request("DELETE", path)
                    for name in remade:
                        await self._drop_remade(name)
                    return await self.hold_volumes(drop, avoid, True, new)
            self._unheld = ""
            for c in (c for c in held if c["Id"] != keep):
                path = f"/containers/{c['Id']}?v=1&force=1"
                await self.engine.request("DELETE", path)
        if self._held_last["volumes"] and not running and wanted:
            logging.warning(
                "the disks and snapshots had no running holder, so a prune could take "
                "them: made %s for their %d volumes", keep, len(wanted)
            )  # fmt: skip
        self._missed("volumes", ["v"] * bool(wanted), set(["v"] * (not running)))

    async def _drop_remade(self, name: str) -> None:
        """Only the engine makes a volume with no labels, for a mount that named one
        gone: hostbox's holder, which left it empty, or its copy, never acknowledged."""
        if await self._volume_labels(name) == {}:
            await self.engine.request("DELETE", f"/volumes/{name}")

    async def _hold_made(self, names: list[str], remove: Callable | None) -> None:
        """What a change made is held before it is said to exist, or it goes. What
        was whole before this call, which has no `remove`, stays when the hold fails."""
        if not self.pool:
            try:
                await self.hold_volumes(new=names)
            except BaseException as why:
                for name in names if remove else ():
                    await self._drop_remade(name)
                if remove:
                    await remove()
                if isinstance(why, base.ListedInPart):  # not before anything was made
                    raise base.RuntimeUnavailable(str(why)) from why
                raise

    async def _keep(self, volumes: set[str], avoid: str) -> str:
        """A holder mounts only volumes that exist: the engine makes one it lacks. Its
        image is the newest template last listed, and listed again once it is gone."""
        name = f"hostbox-keep-{self.install_id}-{token_hex(4)}"
        mounts = [
            {"Type": "volume", "Source": v, "Target": f"/{v}", "ReadOnly": True,
             "VolumeOptions": {"NoCopy": True}}
            for v in sorted(volumes)
        ]  # fmt: skip
        walled = {
            "NetworkMode": "none", "CapDrop": ["ALL"], "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges"], "Memory": 16 * 2**20,
            "MemorySwap": 16 * 2**20, "PidsLimit": 8, "CpuShares": 2, "IpcMode": "none",
            "RestartPolicy": {"Name": "unless-stopped"}, "LogConfig": {"Type": "none"},
            "CgroupParent": self.cgroup_parent or "", "Mounts": mounts,
        }  # fmt: skip
        body = {
            "Entrypoint": HOLDING, "User": "65534:65534", "WorkingDir": "/",
            "StopSignal": "SIGKILL", "HostConfig": walled,
            "Labels": {INSTALL: self.install_id, HOLD: "volumes"},
        }  # fmt: skip
        path, status, said = f"/containers/create?name={quote(name)}", 404, None
        for fresh in (False, True):
            if fresh or self.newest in (None, avoid):
                await self.list_templates()
            if self.newest in (None, avoid):
                said = "no other template to make it from"
                break
            image = self.newest or ""
            declared = await self.plain(image, [f"/{v}" for v in volumes], "hold")
            sent = cover(body | {"Image": image}, declared, COVERED)
            status, said = await self.engine.request("POST", path, sent)
            if status != 404:
                break
        if status == 201:
            start = f"/containers/{name}/start"
            status, said = await self.engine.request("POST", start)
            if status in (204, 304):
                return name
            await self.engine.request("DELETE", f"/containers/{name}?v=1&force=1")
        said = said.get("message", said) if isinstance(said, dict) else said
        raise base.RuntimeUnavailable(f"cannot hold {len(volumes)} volumes: {said}")

    async def _list(self, kind: str, *labels: str) -> list[dict[str, Any]]:
        return await self._labelled(kind, f"{INSTALL}={self.install_id}", *labels)

    async def _labelled(
        self, kind: str, *labels: str, every: bool = True, **filters: list[str]
    ) -> list[dict[str, Any]]:
        """The one way to list for a decision. Of the engine's listings only volumes'
        can come with warnings, and one that does may leave out any volume, so it is
        RuntimeUnavailable: the caller hands out no uid range, removes no holder, and
        lists no disk or snapshot gone. Without `every`, images lose their untagged
        parents, and containers the ones not running."""
        wanted = ({"label": list(labels)} if labels else {}) | filters
        path = f"/{kind}?{'all=1&' * every}filters={quote(json.dumps(wanted))}"
        status, found = await self.engine.request("GET", path)
        if kind != "volumes":
            return found
        found = found if isinstance(found, dict) else {}
        if status != 200 or found.get("Warnings"):
            said = "; ".join(map(str, found.get("Warnings") or []))
            raise base.ListedInPart(PARTIAL, said=said or f"HTTP {status} {found}")
        return found["Volumes"] or []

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
        return int((await self._helper(source, target, uids, COPY)).split()[-1])

    async def _same(self, source: str, target: str) -> None:
        await self._helper(source, target, (0, 0), SAME)

    async def _helper(self, source, target, uids, script) -> bytes:
        """The engine makes a volume it is asked to mount, so the caller checks
        source first. A helper left by a dead hostboxd goes first: it would write
        the target."""
        templates = await self.list_templates()
        if not templates:
            raise base.RuntimeUnavailable("no template to run a copy in")
        request, name = self.engine.request, f"copy-{target}"
        path = f"/containers/{name}"
        await request("DELETE", f"{path}?v=1&force=1")
        image, parent = self.newest or "", self.cgroup_parent
        declared = await self.plain(image, ["/from", "/to"], "copy")
        body = copy_body(
            image, source, target, self.install_id, parent, uids, script, declared
        )

        async def remove_helper():
            self._copying.discard(name)
            await request("DELETE", f"{path}?v=1&force=1")

        self._copying.add(name)
        try:
            await request("POST", f"/containers/create?name={name}", body)
            attach = f"{path}/attach?stream=1&stdout=1&stderr=1"
            reader, writer = await request("POST", attach, attach=True)
            try:
                await request("POST", f"{path}/start")
                said = await helper_said(reader)
            except BaseException:
                # A broken attach must not mask the start error or cancellation.
                with suppress(Exception):
                    writer.close()
                raise
            writer.close()
            _, ended = await request("POST", f"{path}/wait")
            if ended is None or ended["StatusCode"]:
                raise base.RuntimeUnavailable(f"{name} failed: {said[-200:]!r}")
        except BaseException as primary:
            # An engine outage during cleanup must not turn cancellation into a retry.
            try:
                await remove_helper()
            except Exception:
                primary.add_note("Docker copy helper removal also failed")
            raise
        await remove_helper()
        return said

    async def ensure_disk(self, machine_id, size_gib, source) -> None:
        async with self.keeping:  # a removal of a folder nothing named ends first
            self._reading[machine_id] += 1
        try:
            await self._make_disk(machine_id, size_gib, source)
        finally:
            self._reading[machine_id] -= 1

    async def _make_disk(self, machine_id, size_gib, source) -> None:
        *layers, disk = self._volumes(machine_id)
        owners = {await self._owner(name) for name in disk_volumes(machine_id)}
        if owners - {None, self.install_id}:
            raise base.DiskBusy(machine_id)
        if await self._owner(disk) is not None:
            return await self._hold_made(layers, None)  # whole, and held when said
        if source is not None:
            whole = {s.snapshot_id for s in await self.list_snapshots() if s.complete}
            if source not in whole:
                raise base.DiskMissing(machine_id, SNAPSHOT_GONE)
        async with self.picking_uid:  # its listing comes before anything is made
            uid = await self._free_uid()
        labels = {MACHINE: machine_id, GIB: str(size_gib), UID: str(uid)}
        try:
            try:
                mine = {MACHINE: machine_id}
                made = [await self._create_volume(n, Labels=mine) for n in layers]
                options = (
                    await self.pool.make(machine_id, self.uids.project(uid), size_gib)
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
        await self._hold_made(layers, lambda: self.remove_disk(machine_id))

    async def _restore(
        self, machine_id: str, source: str, uid: int, options: dict[str, str]
    ) -> None:
        """The disk volume says a disk is whole, so it is made after the copy. A pool
        disk has no layer to copy into: a volume on its folder stands in for one."""
        target = disk_volumes(machine_id)[0]
        if self.pool:
            labels = {MACHINE: machine_id}
            await self._create_volume(target, Labels=labels, DriverOpts=options)
        while moved := self._moves.get(source):
            await moved.wait()
        async with self.keeping:
            self._reading[source] += 1
        try:
            moving, sealed = moving_volumes(source)
            copy = snapshot_volumes(source)[0]
            copy = moving if await self._owner(sealed) == self.install_id else copy
            await self._copy(copy, target, (self.uids.first, uid))
        finally:
            self._reading[source] -= 1

    async def _free_uid(self) -> int:
        volumes = await self._labelled("volumes", UID)
        taken = {int(volume["Labels"][UID]) for volume in volumes} | self.held_uids
        uid = next(
            (
                uid
                for uid in self.uids.disk_ranges()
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
                path = f"/containers/{helper['Id']}?v=1&force=1"
                await self.engine.request("DELETE", path)

    async def _remove_volumes(self, id: str, names: Iterable[str]) -> None:
        for name in names:
            if await self._owner(name) == self.install_id:
                await self._remove_stranded_helpers(name)
                if (await self.engine.request("DELETE", f"/volumes/{name}"))[0] == 409:
                    raise base.DiskBusy(id)

    async def remove_disk(self, machine_id: str) -> None:
        async with self.keeping:
            await self._remove_disk(machine_id)

    async def _remove_disk(self, machine_id: str) -> None:
        volumes = disk_volumes(machine_id)
        labels = await self._volume_labels(volumes[-1])
        owners = {await self._owner(name) for name in volumes} - {None}
        if owners - {self.install_id}:
            if labels is not None and self.install_id not in owners:
                return
            raise base.DiskBusy(machine_id)
        if self.pool and not owners:
            return await self._remove_stray(self.pool, "disks", machine_id)
        if not self.pool:
            await self.hold_volumes(volumes, locked=True)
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
        saved = {s.snapshot_id: s.size_bytes for s in await self._sealed()}
        remove = partial(self._remove_volumes, snapshot_id, [seal, files])
        if snapshot_id in saved:
            await self._hold_made([files, seal], None)
            return saved[snapshot_id]
        owners = await self._disk_owners(machine_id)
        if None in owners:
            raise base.DiskMissing(machine_id, DISK_GONE)
        container = f"/containers/hostbox-{machine_id}/json"
        running = (await self.engine.request("GET", container))[0] == 200
        taken = {await self._owner(name) for name in (files, seal)}
        if running or owners != {self.install_id} or taken - {None, self.install_id}:
            raise base.DiskBusy(machine_id)
        uid = await self._disk_uid(machine_id)
        async with self.keeping:  # a pool folder is named as it is made
            pool = self.pool
            pooled = {"DriverOpts": pool.snapshot(snapshot_id)} if pool else {}
            await self._create_volume(files, Labels={}, **pooled)
        upper = self._volumes(machine_id)[0]
        size = await self._copy(upper, files, (uid, self.uids.first))
        labels = {SNAPSHOT: snapshot_id, SNAPSHOT_BYTES: str(size)}
        await self._create_volume(seal, Labels=labels, **pooled)
        await self._hold_made([files, seal], remove)
        return size

    async def remove_snapshot(self, snapshot_id: str) -> None:
        if snapshot_id in self._moves:
            raise base.DiskBusy(snapshot_id)
        files, seal = snapshot_volumes(snapshot_id)
        named = [files, *moving_volumes(snapshot_id), seal]
        async with self.keeping:
            owners = {await self._owner(name) for name in named}
            if self.pool and self.install_id not in owners:
                return await self._remove_stray(self.pool, "snapshots", snapshot_id)
            await self.hold_volumes(named, locked=True)
            if self.pool:  # first: the seal lists it until its folder is gone
                await self.pool.remove(snapshot_id, "snapshots")
            await self._remove_volumes(snapshot_id, named)

    async def unpooled(self) -> list[str]:
        found = {v["Name"]: v for v in await self._list("volumes")} if self.pool else {}
        ids = {v["Labels"].get(MOVING) for v in found.values()}
        plain = {v["Labels"].get(SNAPSHOT) for v in found.values() if prunable(v)}
        ids |= {id for id in plain if snapshot_volumes(id)[0] in found}
        return sorted(ids - {None})

    async def pool_snapshot(self, snapshot_id: str) -> bool:
        """True once the snapshot is in the pool, False when it was left to wait."""
        if not self.pool or self._reading[snapshot_id] or snapshot_id in self._moves:
            return False
        self._moves[snapshot_id] = asyncio.Event()
        try:
            return await self._pool_snapshot(snapshot_id, self.pool)
        finally:
            self._moves.pop(snapshot_id).set()

    async def _pool_snapshot(self, id: str, pool: DiskPool) -> bool:
        (files, seal), (moving, moved) = snapshot_volumes(id), moving_volumes(id)
        started = time.monotonic()
        async with self.keeping:
            found = {v["Name"]: v for v in await self._list("volumes")}
        if moved in found and pool.holds(id) and moving in found:
            size, options = found[moved]["Labels"][SNAPSHOT_BYTES], pool.snapshot(id)
            await self._bind(moving, {MOVING: id}, options, found[moving])
            await self._bind(moved, {SNAPSHOT: id}, options, found[moved])
            again = prunable(found.get(files))  # a cut left it: compared again
        elif seal in found and not prunable(found[seal]):
            await self._remove_volumes(id, [moving])  # moved: a cut left it
            return True
        elif prunable(found.get(seal)) and prunable(found.get(files)):
            size, options = found[seal]["Labels"][SNAPSHOT_BYTES], pool.snapshot(id)
            if moved not in found:  # a copy cut short, unsealed: it and its bytes go
                if moving in found:
                    await self._bind(moving, {MOVING: id}, options, found[moving])
                await self._remove_volumes(id, [moving])
                await pool.remove(id, "snapshots")
            if (free := pool.free()) < int(size):
                said = f"the disk pool has no room for it: it takes {size} bytes"
                raise base.MoveFailed(f"{said}, and {free} are free", code="no_room")
            options, again = pool.snapshot(id), False
            await self._bind(moving, {MOVING: id}, options)
            try:
                if await self._owner(files) != self.install_id:
                    raise base.RuntimeUnavailable(f"{files} {GONE}")
                await self._copy(files, moving, (self.uids.first, self.uids.first))
                if await self._owner(files) != self.install_id:  # made anew, empty
                    raise base.RuntimeUnavailable(f"{files} {GONE}")
                await self._same(files, moving)
            except BaseException as why:
                try:
                    await self._remove_volumes(id, [moving])
                    await pool.remove(id, "snapshots")
                except Exception:
                    if not isinstance(why, asyncio.CancelledError):
                        raise
                    why.add_note("Snapshot migration cleanup also failed")
                if type(why) is base.RuntimeUnavailable:
                    raise base.MoveFailed(str(why), code="copy_failed") from why
                raise
            await self._bind(moved, {SNAPSHOT: id, SNAPSHOT_BYTES: size}, options)
        else:
            return False
        try:
            if not pool.holds(id):
                raise base.RuntimeUnavailable(f"the pool folder of {id} went")
            if again and await self._owner(files) == self.install_id:
                await self._same(files, moving)
        except base.RuntimeUnavailable as why:
            plain = await self._owner(files) if prunable(found.get(files)) else None
            if plain == self.install_id:  # so the next move copies again
                await self._remove_volumes(id, [moved])
            if type(why) is base.RuntimeUnavailable:
                raise base.MoveFailed(str(why), code="copy_failed") from why
            raise
        async with self.keeping:
            plain = [name for name in (seal, files) if prunable(found.get(name))]
            await self.hold_volumes([files, seal], locked=True)
            await self._remove_volumes(id, plain)  # the seal first: it lists the copy
            await self._bind(files, {}, options)
            await self._bind(seal, {SNAPSHOT: id, SNAPSHOT_BYTES: size}, options)
            await self._remove_volumes(id, [moved, moving])
        took, said = time.monotonic() - started, "moved snapshot %s into the pool: %s"
        SAID.info(f"{said} bytes in %.1f s", id, size, took)
        return True

    async def _bind(self, name: str, labels: dict, options: dict, made=None) -> None:
        if made is None:
            await self._create_volume(name, Labels=labels, DriverOpts=options)
            made = (await self.engine.request("GET", f"/volumes/{name}"))[1] or {}
        wanted, has = {INSTALL: self.install_id} | labels, made.get("Labels") or {}
        if made.get("Options") != options or wanted.items() - has.items():
            said = f"{name} is another's, or not on {options['device']}"
            said += ": it and the snapshot are left as is"
            raise base.MoveFailed(said, code="not_own_volume")

    async def list_snapshots(self) -> list[base.SnapshotInfo]:
        sealed = await self._sealed()
        strays = await self._strays("snapshots", [s.snapshot_id for s in sealed])
        return sealed + [base.SnapshotInfo(id, n, False) for id, n in strays.items()]

    async def _sealed(self) -> list[base.SnapshotInfo]:
        """Listed by the seal, or a move's while that is gone, so a cut stays listed."""
        found = {v["Name"]: v for v in await self._list("volumes")}
        seals = [v for v in found.values() if SNAPSHOT in v["Labels"]]
        seals.sort(key=lambda v: v["Name"].startswith("hostbox-snapshot-"))
        once = {seal["Labels"][SNAPSHOT]: seal for seal in seals}
        return [_snapshot_info(seal, found) for seal in once.values()]

    async def list_disks(self) -> list[base.DiskInfo]:
        found = {v["Name"]: v["Labels"] for v in await self._list("volumes", MACHINE)}
        machines = sorted({labels[MACHINE] for labels in found.values()})
        strays = await self._strays("disks", machines)
        disks = [_disk_info(m, self._volumes(m), found) for m in machines]
        return disks + [base.DiskInfo(id, n, False) for id, n in strays.items()]

    async def _strays(self, kind: str, listed: list[str]) -> dict[str, int]:
        """The pool's folders of the kind that only `_stray` keeps, with their bytes."""
        if not self.pool or not (found := sorted(self.pool.folders(kind) - {*listed})):
            return {}
        try:
            volumes = await self._labelled("volumes")
        except base.RuntimeUnavailable as why:
            logging.warning("no pool folder is listed as an orphan: %s", why)
            return {}
        strays = {}
        for id in found:
            with suppress(base.RuntimeUnavailable, FileNotFoundError):
                strays[id] = await self._stray(self.pool.root / kind / id, volumes)
        return strays

    async def _stray(self, folder: Path, volumes: list[dict[str, Any]]) -> int:
        """The bytes of a pool folder that nothing names and in which nothing changed
        for a tick, or RuntimeUnavailable saying what keeps it."""
        id, kind = folder.name, folder.parent.name
        names = [*snapshot_volumes(id), *moving_volumes(id)]
        names = names if kind == "snapshots" else disk_volumes(id)
        named, real = {v["Name"] for v in volumes}, os.path.realpath(folder)
        bound = {(v.get("Options") or {}).get("device") for v in volumes} - {None}
        on = {os.path.realpath(d) + "/" for d in bound}  # however it is spelled
        if id in self._moves or self._reading[id]:
            why = "a move, a restore or a new disk of this hostboxd is using its folder"
        elif named.intersection(names) or any(d.startswith(real + "/") for d in on):
            why = "a volume, of this install or not, names its folder"
        elif await self._labelled("containers/json", volume=names):
            why = "a container mounts a volume of it"
        else:
            size, newest = await asyncio.to_thread(used, folder)
            if newest < time.time() - SETTLED_SECONDS:
                return size
            why = f"its folder changed less than {SETTLED_SECONDS} seconds ago"
        raise base.RuntimeUnavailable(f"{why}: it is left as is")

    async def _remove_stray(self, pool: DiskPool, kind: str, id: str) -> None:
        """Under keeping, from listings taken now. Another install takes no lock of
        this one, so for its objects this recheck before the removal is the guard."""
        with suppress(FileNotFoundError):
            await self._stray(pool.root / kind / id, await self._labelled("volumes"))
            await pool.remove(id, kind)

    async def measure_disks(self) -> dict[str, int]:
        if self.pool:
            taken = await self.pool.taken()
            disks = [v["Labels"] for v in await self._list("volumes", UID)]
            project = self.uids.project
            use = {d[MACHINE]: taken.get(project(int(d[UID])), 0) for d in disks}
            return (await self._strays("disks", [*use])) | use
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
                raise base.DiskMissing(spec.machine_id, DISK_GONE)
            if spec.restore:
                raise base.ImageMissing(spec.machine_id)
            create = f"/containers/create?name=hostbox-{spec.machine_id}"
            uid = await self._disk_uid(spec.machine_id)
            device = self.pool.device() if self.pool else None
            proxied = isinstance(spec.network, base.ProxyOnly)
            declared = await self.declared(spec.template_digest)
            if declared is None:
                version = spec.template_digest.removeprefix("sha256:")[:12]
                raise base.HostRefused(VERSION_GONE.format(spec.template_id, version))
            if bad := [(p, why) for p in declared if (why := unfit(p))]:
                said = HIDES.format(spec.template_digest, *bad[0], "machine")
                raise base.HostRefused(said + REBUILD)
            network = await self._ensure_network(spec) if proxied else None
            body = create_body(
                spec, uid, self.cgroup_parent, device, network, declared
            )
            code, reply = await self.engine.request("POST", create, body)
            if code == 404:
                why = reply.get("message") if isinstance(reply, dict) else None
                if str(why).startswith("No such image"):
                    version = spec.template_digest.removeprefix("sha256:")[:12]
                    gone = VERSION_GONE.format(spec.template_id, version)
                    raise base.HostRefused(gone, f"POST {create}: ")
                raise base.RuntimeUnavailable(
                    why or f"no template {spec.template_digest}", f"POST {create}: "
                )
            return await self.ensure_instance(spec)
        labels = inspected["Config"]["Labels"]
        mine = labels.get(INSTALL) == self.install_id
        if not mine or labels.get(INSTANCE) != spec.instance_id:
            raise base.DiskBusy(spec.machine_id)
        built = False  # whether this call checked the proxy image
        if inspected["State"]["Status"] == "created":
            declared = await self.declared(spec.template_digest) or ()
            try:
                bad = await linked(self.engine, inspected["Id"], declared)
            except Unwalked as error:  # not started, and tried again
                raise base.RuntimeUnavailable(str(error), "volumes: ") from error
            if bad:
                await self.engine.request("DELETE", f"{path}?v=1&force=1")
                way = f"follow the link {bad[1]} onto {bad[3]}"
                said = HIDES.format(spec.template_digest, bad[0], way, "machine")
                raise base.HostRefused(said + REBUILD)
            if built := inspected["HostConfig"]["NetworkMode"] != "none":
                await self._ensure_image()
            tree = disk_tree(int(labels[UID]))
            await self.engine.request("PUT", f"{path}/archive?path=/data", tree)
            if built:
                await self._unjoin(inspected)
            await self.engine.request("POST", f"{path}/start")
            _, inspected = await self.engine.request("GET", f"{path}/json")
        elif built := inspected["HostConfig"]["NetworkMode"] != "none":
            await self._ensure_image()  # before the guest's turn, which listings take
        await self._isolate(inspected, built)
        if isinstance(spec.network, base.ProxyOnly):
            await self._egress()
        try:
            async with asyncio.timeout(USERS_SECONDS):
                await self._trust_once(inspected)  # its bundle waits for the users
                await self._users_written(inspected, USERS_WRITTEN)
        except TimeoutError as error:
            raise base.RuntimeUnavailable(NO_USERS) from error
        return _status(inspected)

    async def _users_written(self, inspected: dict[str, Any], script: str) -> None:
        """A guest is ready only once process 1 has written its users, or the first
        exec cannot name its own uid: one exec as init asks, once a start."""
        guest, started = inspected["Id"], _started(inspected)
        running = inspected["State"]["Status"] == "running"
        if not running or self.users_seen.get(guest, ()) == started:
            return
        user = exec_as(inspected["Config"]["Labels"], "init")
        try:
            await self._said(guest, [*base.SHELL, script], user)
        except base.NotSent:
            raise  # the guest stopped: the next look says how
        except base.RuntimeUnavailable as error:
            raise base.RuntimeUnavailable(NO_USERS) from error
        self.users_seen[guest] = started

    async def update_egress(self, instance_id: str, network: base.NetworkSpec) -> None:
        """The policy reads each machine's hosts from `allowed`, not `network`."""
        if self.allowed is None:
            raise base.Unsupported("egress")
        summary = await self._summary(instance_id)
        if summary is None or summary["State"] != "running":
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        try:
            await self._egress()
        except base.RuntimeUnavailable:
            request = self.engine.request
            async with self.sending:  # so no swap lands between the look and the delete
                found, proxy = await request("GET", f"/containers/{self.proxy}/json")
                if found == 200 and proxy["Config"]["Image"] != egress.tag():
                    # An older proxy takes no policy from this release, so it cannot
                    # take this change: no proxy refuses everything until one runs.
                    await request("DELETE", f"/containers/{proxy['Id']}?force=1")
                    self.sent = (None, b"")
            raise

    async def _isolate(self, inspected: dict[str, Any], built=False) -> bool:
        """A guest on a network is ready only once its network namespace has lost
        the engine's resolver: after a failed helper, a crash, or a restart too.
        A guest that keeps it is removed. `built`: the launch that started it has
        just checked the proxy image, which the helper runs. A guest kept with no
        image raises _Unbuilt. True once it ran."""
        state, guest = inspected["State"], inspected["Id"]
        on_network = inspected["HostConfig"]["NetworkMode"] != "none"
        if not on_network or state["Status"] != "running":
            return False
        instance = inspected["Config"]["Labels"].get(INSTANCE, "")
        async with self._turn(guest):
            if self.isolated.get(guest) == state["StartedAt"]:
                return False
            if guest in self.isolated or self.walled.get(instance, guest) != guest:
                await self._unjoin(inspected)  # started again, or replaced, in this run
            if not built:
                await self._image_or_rebuild(egress.tag())
            try:
                await self._deny_dns(inspected["Name"].lstrip("/"))
            except BaseException:
                self.isolated.pop(guest, None)
                self.walled.pop(instance, None)
                await self.engine.request("DELETE", f"/containers/{guest}?v=1&force=1")
                raise
            self.isolated[guest] = state["StartedAt"]
            self.walled[instance] = guest
            return True

    async def _unjoin(self, inspected: dict[str, Any]) -> None:
        """Each start of a guest gets a new network namespace, with the resolver
        again: the engine deletes a container's sandbox when it stops. So before a
        new container, or one started again, runs there, the proxy leaves its
        network until that start's helper has run."""
        name, request = inspected["HostConfig"]["NetworkMode"], self.engine.request
        async with self.sending:
            self.walled.pop(inspected["Config"]["Labels"].get(INSTANCE, ""), None)
            found, proxy = await request("GET", f"/containers/{self.proxy}/json")
            if found == 200 and name in (proxy["NetworkSettings"]["Networks"] or {}):
                body = {"Container": proxy["Id"], "Force": True}
                await request("POST", f"/networks/{name}/disconnect", body)

    async def _current(self, instance: str) -> bool:
        """Whether the guest whose helper ran for this instance still runs in the
        start it ran in, so no other container or start stands on a stale record."""
        if (guest := self.walled.get(instance)) is None:
            return False
        found, inspected = await self.engine.request("GET", f"/containers/{guest}/json")
        state = inspected.get("State") or {} if found == 200 else {}
        started = state.get("Status") == "running" and state.get("StartedAt")
        return bool(started) and self.isolated.get(guest) == started

    @asynccontextmanager
    async def _turn(self, guest: str) -> AsyncIterator[None]:
        """One isolation of a guest at a time. The last task to leave a guest with
        no record takes the lock away with it."""
        turn = self.isolating.setdefault(guest, _Turn())
        turn.users += 1
        try:
            async with turn:
                yield
        finally:
            turn.users -= 1
            if not turn.users and guest not in self.isolated | self.trusted:
                del self.isolating[guest]

    async def _forget(self, guest: str) -> None:
        async with self._turn(guest):
            self.isolated.pop(guest, None)
            self.walled = {i: g for i, g in self.walled.items() if g != guest}
            self.trusted.pop(guest, None)
            self.users_seen.pop(guest, None)

    async def _ensure_network(self, spec: base.InstanceSpec) -> tuple:
        """A new network holds new placeholders for the secrets that still exist."""
        request, name = self.engine.request, f"hostbox-{spec.machine_id}"
        if (await request("GET", f"/networks/{name}"))[0] == 404:
            labels = {INSTALL: self.install_id, MACHINE: spec.machine_id,
                      INSTANCE: spec.instance_id, "hostbox.run": spec.run,
                      egress.HOSTS: json.dumps(list(spec.network.hosts))}  # fmt: skip
            chosen = {s: f"hostboxsec_{token_hex(16)}"
                      for s in spec.network.secrets if self.grant(s)}  # fmt: skip
            labels |= {egress.SECRETS: json.dumps(chosen)} if chosen else {}
            async with self.picking_network:
                index = egress.free_index((await request("GET", "/networks"))[1])
                if index is None:
                    raise base.RuntimeUnavailable("every machine network is taken")
                body = egress.network_body(name, index, labels)
                await request("POST", "/networks/create", body)
        _, network = await request("GET", f"/networks/{name}")
        labels = network["Labels"] or {}
        mine = {INSTALL: self.install_id, INSTANCE: spec.instance_id}
        if mine.items() - labels.items():
            raise base.DiskBusy(spec.machine_id)
        chosen = json.loads(labels.get(egress.SECRETS, "{}"))
        return name, *egress.placed(network), chosen

    async def _egress(self) -> None:
        """Each call compares the whole egress with what the engine holds and mends
        every difference, whatever happened before: the proxy runs this package's
        image, joins its route out and each machine network at its own address and
        no other network, and its process holds the policy for every machine network.
        It joins a machine network only once that guest's resolver is gone, and
        keeps a join in place: while the guest has the resolver, the resolver
        answers the proxy's address, asked backwards, with the install's id."""
        request = self.engine.request
        if self.sent[0] is None:
            await self._before_swap()
        async with self.sending:
            networks = await self._list("networks", egress.HOSTS)
            if not networks:
                found, proxy = await request("GET", f"/containers/{self.proxy}/json")
                running = found == 200 and proxy["State"]["Running"]
                if running and proxy["Config"]["Image"] != egress.tag():
                    await request("DELETE", f"/containers/{self.proxy}?force=1")
                    self.sent = (None, b"")
                elif running and self.sent != (_started(proxy), self._policy([])):
                    await self._send_policy()
                return
            out = egress.out_body(self.install_id)
            if (await request("GET", f"/networks/{out['Name']}"))[0] == 404:
                await request("POST", "/networks/create", out)
            proxy = await self._ensure_proxy(out["Name"])
            wanted = {net["Name"]: egress.placed(net)[0] for net in networks}
            settings = proxy["NetworkSettings"]["Networks"] or {}
            joined = {name: given.get("IPAddress") for name, given in settings.items()}
            for name, address in joined.items():
                if name != out["Name"] and wanted.get(name) != address:
                    body = {"Container": proxy["Id"], "Force": True}
                    await request("POST", f"/networks/{name}/disconnect", body)
            if out["Name"] not in joined:
                body = {"Container": proxy["Id"]}
                await request("POST", f"/networks/{out['Name']}/connect", body)
            for net in networks:
                name, address = net["Name"], wanted[net["Name"]]
                instance = net["Labels"][INSTANCE]
                if joined.get(name) != address and await self._current(instance):
                    config = {"IPAMConfig": {"IPv4Address": address}}
                    body = {"Container": proxy["Id"], "EndpointConfig": config}
                    await request("POST", f"/networks/{name}/connect", body)
            if any(egress.SECRETS in net["Labels"] for net in networks):
                await self._authority()
            if self.sent != (_started(proxy), self._policy(networks)):
                await self._send_policy()

    async def _before_swap(self) -> None:
        """A proxy of another image or user is replaced. Its image is built, and the
        helper of each running guest runs, while it still serves: a helper acts in
        its guest's network namespace alone. So the new proxy joins every machine
        network and takes the policy in one pass, and egress stops for the swap.
        With no proxy, its image is built here too, outside the senders' lock."""
        request = self.engine.request
        found, proxy = await request("GET", f"/containers/{self.proxy}/json")
        if found == 200 and _made(proxy) == (egress.tag(), self._proxy_user()):
            return
        if not await self._list("networks", egress.HOSTS):
            return  # removed, with no machine for a new one to serve
        await self._ensure_image()  # before the lock each sender and listing waits for
        if found != 200:
            return
        lanes = asyncio.Semaphore(HELPERS)

        async def isolate(summary: dict[str, Any]) -> None:
            path = f"/containers/{summary['Id']}/json"
            async with lanes:
                listed, reply = await request("GET", path)
                with suppress(base.RuntimeUnavailable):
                    _ = listed == 200 and await self._isolate(reply, built=True)

        guests = await self._list("containers/json", INSTANCE)
        await asyncio.gather(*map(isolate, guests))

    def _policy(self, networks: list[dict[str, Any]]) -> bytes:
        entries = egress.policy(networks, self.grant, self.allowed and self.allowed())
        if self.ca and any("secrets" in entry for entry in entries):
            return json.dumps({"policy": entries, "authority": self.ca}).encode()
        return json.dumps(entries).encode()

    async def _authority(self) -> None:
        """The install's certificate authority, made once by the proxy's openssl
        and kept in a file that only hostbox's user reads."""
        if self.ca or self.authority is None:
            return
        self.ca = durable.read_json(self.authority)
        if self.ca is None:
            made = await self._said(self.proxy, [*egress.CONTROL, "authority"], PROXY)
            ca = json.loads(made)
            await asyncio.to_thread(durable.write, self.authority, made)
            self.ca = ca

    async def _trust_once(self, inspected: dict[str, Any]) -> None:
        """A guest that holds a placeholder is ready only once its bundle is written,
        and /run starts empty, so each start of the guest writes it again."""
        guest, env = inspected["Id"], inspected["Config"].get("Env") or ()
        started = _started(inspected)
        running = inspected["State"]["Status"] == "running"
        if not running or f"{TRUST[0]}={BUNDLE}" not in env:
            return
        async with self._turn(guest):
            if guest not in self.trusted or self.trusted[guest] != started:
                await self._trust(inspected)
                self.trusted[guest] = self.users_seen[guest] = started

    async def _trusted_status(self, inspected: dict[str, Any]) -> base.InstanceStatus:
        status = _status(inspected)
        try:
            async with asyncio.timeout(LISTED_USERS_SECONDS):
                await self._trust_once(inspected)
                await self._users_written(inspected, USERS_THERE)
        except (TimeoutError, base.RuntimeUnavailable):
            return replace(status, phase="starting")
        return status

    async def _trust(self, inspected: dict[str, Any]) -> None:
        """The guest's bundle: its template's authorities and the install's."""
        if self.ca is None:
            raise base.RuntimeUnavailable("the install has no certificate authority")
        user = exec_as(inspected["Config"]["Labels"], "init")
        argv = [*base.SHELL, WRITE_BUNDLE]
        await self._said(inspected["Id"], argv, user, self.ca["cert"].encode())

    async def _said(self, container, argv, user, given: bytes = b"") -> bytes:
        """What argv prints on stdout. One that fails raises."""
        ran, reader, writer = await self._start(container, argv, user, stdin=True)
        with _owned_stream(writer, "attached"):
            writer.write(given)
            writer.write_eof()
            try:
                async with asyncio.timeout(30):
                    said = [(kind, data) async for kind, data in frames(reader)]
            except TimeoutError as error:
                raise base.RuntimeUnavailable(f"{argv[0]} did not end") from error
        for _ in range(20):  # a stream can end just before the engine records it
            ended = (await self.engine.request("GET", f"/exec/{ran}/json"))[1]
            if not ended.get("Running") and ended.get("ExitCode") is not None:
                break
            await asyncio.sleep(0.05)
        else:  # a stream that dropped is no answer: the command may still run
            raise base.RuntimeUnavailable(f"{argv[0]} did not end")
        if ended["ExitCode"]:
            errors = b"".join(data for kind, data in said if kind == "stderr")
            raise base.RuntimeUnavailable(f"{argv[0]} failed: {errors[-200:]!r}")
        return b"".join(data for kind, data in said if kind == "stdout")

    async def _ensure_image(self) -> None:
        """The proxy and the resolver helper run this package's proxy image, built
        here if the engine lacks it. What its build made is recorded once a run, so a
        run killed before it recorded is made up for by the next. Its caller holds
        no lock a listing waits for; under one, `_image_or_rebuild`."""
        request, image = self.engine.request, egress.tag()
        if LISTING.get():
            return await self._image_or_rebuild(image)
        async with self.building:
            if (await request("GET", f"/images/{image}/json"))[0] == 404:
                if time.monotonic() < self.unbuilt[0]:
                    raise _Unbuilt(self.unbuilt[1])
                ids = []
                if self.proxy_built:
                    listed = (await request("GET", "/images/json?all=1"))[1]
                    ids = [x["Id"] for x in listed]
                pinned = await self._base(image, ids)
                if self.proxy_built:  # what the engine held is kept before the build
                    held = [*ids, pinned]  # the base is the pull's, never the build's
                    await asyncio.to_thread(self.proxy_built, image, held, [])
                built = f"/build?t={quote(image)}&labels={quote(egress.IMAGE_LABELS)}"
                with suppress(ValueError, base.RuntimeUnavailable):  # in documents
                    await request("POST", built, egress.context(), timeout=600)
                if (await request("GET", f"/images/{image}/json"))[0] == 404:
                    if self.proxy_built:  # no build, so no listing to claim by
                        await asyncio.to_thread(self.proxy_built, image, None, [])
                    raise self._unbuilt(f"the proxy image {image} did not build")
                if self.unbuilt[1]:
                    logging.info("the proxy image %s built", image)
                self.proxy_noted, self.unbuilt = False, (0.0, "")
            if self.proxy_built and not self.proxy_noted:
                chain, rooted = await self._chain(image)
                await asyncio.to_thread(self.proxy_built, image, None, chain, rooted)
                self.proxy_noted = True

    def _unbuilt(self, said: str) -> _Unbuilt:
        if not self.unbuilt[1]:
            logging.warning(UNBUILT.format(said))
        self.unbuilt = (time.monotonic() + REBUILD_AFTER, said)
        return _Unbuilt(said)

    async def _base(self, image: str, listed: list[str]) -> str:
        """The id of the image the proxy's Dockerfile pins, which hostbox pulls itself
        where the engine lacks it, and records as pulled as soon as the pull ends,
        unless the listing taken just before held that id."""
        request, ref = self.engine.request, egress.base()
        found, said = await request("GET", f"/images/{ref}/json")
        if found == 200:
            return (said or {}).get("Id", "")
        name, digest = ref.split("@")
        name = re.sub(r":[^:/]*$", "", name)
        pull = f"/images/create?fromImage={quote(name)}&tag={quote(digest)}"
        # A pull the engine refused stops here, even where the base answers after it:
        # then the owner pulled it meanwhile, and hostbox neither builds nor claims it.
        try:
            _, (_, reply) = await request("POST", pull, bare=True, timeout=600)
            why = pull_error(reply)
        except base.RuntimeUnavailable as error:
            why = str(error)
        if not why:
            found, said = await request("GET", f"/images/{ref}/json")
        if why or found != 200:
            said = f"the proxy image {image} did not build: its base {ref} did not pull"
            raise self._unbuilt(f"{said}: {why or 'the engine has none'}")
        if self.proxy_pulled and said["Id"] not in listed:
            await asyncio.to_thread(self.proxy_pulled, said["Id"])
        return said["Id"]

    async def _image_or_rebuild(self, image: str) -> None:
        """For a listing, and under any lock a listing waits for: builds nothing and
        waits for no build. An image the engine lacks, or one it cannot be asked
        about, raises _Unbuilt at once, and one build runs behind, as does the
        record of an image this run has not noted."""
        found = 0
        with suppress(base.RuntimeUnavailable):
            found = (await self.engine.request("GET", f"/images/{image}/json"))[0]
        if found == 200 and (self.proxy_noted or not self.proxy_built):
            return
        if self.rebuild is None or self.rebuild.done():
            self.rebuild = asyncio.create_task(self._behind())
        if found != 200:
            said = self.unbuilt[1] or f"the proxy image {image} is being built"
            raise _Unbuilt(said)

    async def _behind(self) -> None:
        LISTING.set(False)  # in this task's own context
        with suppress(base.RuntimeUnavailable, OSError, ValueError):  # said once
            await self._ensure_image()

    async def _chain(self, image: str) -> tuple[list[str], bool]:
        """The image's id, then each parent's, as the engine links them, and whether
        the walk reached the one with no parent."""
        chain: list[str] = []
        while image and len(chain) < 128:
            found, said = await self.engine.request("GET", f"/images/{image}/json")
            if found != 200:
                return chain, False
            chain.append(said["Id"])
            image = said.get("Parent") or ""
        return chain, not image

    async def _ensure_proxy(self, out: str) -> dict[str, Any]:
        """The proxy runs this package's proxy image."""
        request, image = self.engine.request, egress.tag()
        path = f"/containers/{self.proxy}"
        found, proxy = await request("GET", f"{path}/json")
        user = self._proxy_user()
        made = found == 200 and _made(proxy)
        if made != (image, user):
            await self._image_or_rebuild(image)  # an older proxy serves meanwhile
        if made and made != (image, user):
            found, _ = await request("DELETE", f"{path}?force=1")
            self.sent = (None, b"")
        if found != 200:
            body = egress.create_body(self.install_id, image, out, user)
            await request("POST", f"/containers/create?name={self.proxy}", body)
            found, proxy = await request("GET", f"{path}/json")
            if found != 200:
                raise base.RuntimeUnavailable(f"the proxy {self.proxy} was not made")
        if not proxy["State"]["Running"]:
            await request("POST", f"{path}/start")
            _, proxy = await request("GET", f"{path}/json")
        return proxy

    def _proxy_user(self) -> str:
        uid = self._proxy_uid()
        return f"{uid}:{uid}"

    def _proxy_uid(self) -> int:
        """A uid from the microVMs' part of the guests' range, claimed by a link to
        `<install id>/egress` as a microVM's is, so no other process on the host runs
        as it. A restarted hostboxd finds it by the link."""
        if self.proxy_uid is None:
            owner, links = self.egress_owner, uid_claims.CLAIMS.glob("[0-9]*")
            mine = (int(link.name) for link in links if _links_to(link, owner))
            uids = self.uids.microvm_uids()
            free = (uid for uid in uids if uid_claims.claim(uid, owner))
            self.proxy_uid = next(chain(mine, free), None)
        if self.proxy_uid is None:
            raise base.RuntimeUnavailable("no uid is free for the proxy")
        return self.proxy_uid

    async def _deny_dns(self, guest: str) -> None:
        request, name = self.engine.request, f"{guest}-dns"
        body = egress.deny_dns_body(egress.tag(), guest, self.install_id)
        await request("DELETE", f"/containers/{name}?force=1")
        try:
            await request("POST", f"/containers/create?name={name}", body)
            await request("POST", f"/containers/{name}/start")
            waited, ended = await request("POST", f"/containers/{name}/wait")
        finally:
            await request("DELETE", f"/containers/{name}?force=1")
        if waited != 200 or ended["StatusCode"]:
            raise base.RuntimeUnavailable(f"{guest} kept the engine's resolver")

    async def _send_policy(self) -> None:
        """Under `sending`, each try reads the policy again just as its bytes go. A
        proxy that restarted holds no policy until it is sent one again."""
        request = self.engine.request
        for tried in range(1, 51):
            _, before = await request("GET", f"/containers/{self.proxy}/json")
            if not ((before or {}).get("State") or {}).get("Running"):
                raise base.RuntimeUnavailable(f"{self.proxy} is not running")
            networks = await self._list("networks", egress.HOSTS)
            reader, writer = await self._attach(self.proxy)
            with _owned_stream(writer, "attached"):
                sent, tag = self._policy(networks), token_hex(8)
                try:
                    writer.write(egress.asked(sent, tag))
                    async with asyncio.timeout(POLICY_SECONDS):
                        said = await proxy_said(reader, tag)
                except TimeoutError:
                    # The next sender takes the lock and reads the policy anew.
                    raise base.RuntimeUnavailable("the proxy took no policy") from None
            if not said.get("ok"):
                SAID.debug("the proxy took no policy on try %d: %r", tried, said)
                await asyncio.sleep(0.1)
                continue
            _, after = await request("GET", f"/containers/{self.proxy}/json")
            if (started := _started(after)) != _started(before):
                continue
            if started != self.sent[0]:
                SAID.info(SENT, self.proxy, len(networks), _since(started), started,
                          tried)  # fmt: skip
            self.sent = (started, sent)
            return
        raise base.RuntimeUnavailable(f"the proxy took no policy: {said!r}")

    async def _attach(self, container: str):
        """The running proxy's own stdin and stdout, through the engine's attach."""
        path = f"/containers/{container}/attach?stream=1&stdin=1&stdout=1"
        return await self.engine.request("POST", path, attach=True)

    async def keep_policy(self, again: float = 1) -> None:
        """The proxy holds its policy in memory alone, and the engine starts it again
        by its restart policy, without hostboxd, so each start the engine reports is
        sent the policy at once. Each connection to the engine's events sends it too,
        for a start while there was none."""
        wanted = {"type": ["container"], "event": ["start"], "container": [self.proxy]}
        path = f"/events?filters={quote(json.dumps(wanted))}"
        while True:
            try:
                reader, writer = await self.engine.request("GET", path, stream=True)
                with _owned_stream(writer, "event"):
                    await self._egress()
                    while await reader.readline():
                        SAID.debug("the engine reported a start of the proxy")
                        await self._egress()
            except (base.RuntimeUnavailable, OSError, ValueError) as why:
                if not isinstance(why, _Unbuilt):  # which the build says once
                    logging.warning("the proxy's policy waits for the engine: %s", why)
            await asyncio.sleep(again)

    async def _summary(self, instance_id: str) -> dict[str, Any] | None:
        found = await self._list("containers/json", f"{INSTANCE}={instance_id}")
        return found[0] if found else None

    async def _container(self, instance_id: str) -> tuple[str, dict] | None:
        summary = await self._summary(instance_id)
        return (summary["Id"], summary["Labels"]) if summary else None

    async def destroy_instance(self, instance_id: str, grace_seconds: int = 0) -> None:
        found = await self._container(instance_id)
        if found is not None:
            try:
                await self._remove(*found, grace_seconds)
            finally:
                await self._forget(found[0])
        for network in await self._list("networks", f"{INSTANCE}={instance_id}"):
            _, network = await self.engine.request("GET", f"/networks/{network['Id']}")
            path = f"/networks/{network['Id']}"
            for joined in network.get("Containers") or {}:
                body = {"Container": joined, "Force": True}
                await self.engine.request("POST", f"{path}/disconnect", body)
            await self.engine.request("DELETE", path)
            with suppress(base.RuntimeUnavailable):
                await self._egress()

    async def _remove(self, container: str, labels: dict, grace_seconds: int) -> None:
        for user, command, seconds in base.GRACE if grace_seconds > 0 else ():
            with suppress(base.RuntimeUnavailable):
                argv = [*base.SHELL, command]
                await self.capture(container, argv, exec_as(labels, user), seconds)
        path = f"/containers/{container}"
        stop = f"{path}/stop?signal=SIGTERM&t={grace_seconds}"  # not the image's
        await self.engine.request("POST", stop, timeout=grace_seconds + 30)
        for _ in range(100):  # with what the engine made for the image's volumes
            await self.engine.request("DELETE", f"{path}?v=1&force=1")
            if (await self.engine.request("GET", f"{path}/json"))[0] == 404:
                return
            await asyncio.sleep(0.05)
        raise base.RuntimeUnavailable(f"{container} is still there after removal")

    async def list_instances(self) -> list[base.InstanceStatus]:
        token = LISTING.set(True)  # in this call's context, and each task it makes
        try:
            return await self._listed()
        finally:
            LISTING.reset(token)

    async def _listed(self) -> list[base.InstanceStatus]:
        # Read before the listing, so a guest made since is kept.
        recorded = set(self.isolated | self.trusted | self.users_seen)
        found = await self._list("containers/json", INSTANCE)
        for gone in recorded - {summary["Id"] for summary in found}:
            await self._forget(gone)
        lanes, waiting = asyncio.Semaphore(HELPERS), set()

        async def look(summary: dict[str, Any]) -> dict[str, Any] | None:
            async with lanes:
                path = f"/containers/{summary['Id']}/json"
                listed, reply = await self.engine.request("GET", path)
                try:
                    ran = listed == 200 and await self._isolate(reply)
                except _Unbuilt:  # kept, and not ready, so the reconciler leaves it
                    waiting.add(summary["Id"])
                    ran = False
                except base.RuntimeUnavailable:
                    return None
            if ran:  # joined as its own helper ends, not after every other's
                with suppress(base.RuntimeUnavailable):
                    await self._egress()
            return reply if listed == 200 else None

        replies = [x for x in await asyncio.gather(*map(look, found)) if x]
        with suppress(base.RuntimeUnavailable):
            await self._egress()
        looks = asyncio.Semaphore(USERS_LOOKS)  # a stalled guest holds one, 2 s

        async def status(reply: dict[str, Any]) -> base.InstanceStatus | None:
            if reply["Id"] in waiting:
                return replace(_status(reply), phase="starting")
            async with looks:
                with suppress(base.RuntimeUnavailable):
                    return await self._trusted_status(reply)

        found = [x for x in await asyncio.gather(*map(status, replies)) if x]
        seen = {status.instance_id for status in found}
        return found + [
            base.InstanceStatus(
                labels[INSTANCE], labels[MACHINE], "exited", "exited",
                datetime.fromisoformat(network["Created"]),
            )
            for network in await self._list("networks", egress.HOSTS)
            for labels in [network["Labels"]]
            if labels[INSTANCE] not in seen
        ]  # fmt: skip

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

    async def _start(
        self, container, argv, user, cwd="/", env=(), stdin=False, token=""
    ):  # fmt: skip
        body = {"AttachStdout": True, "AttachStderr": True, "AttachStdin": stdin}
        body |= {"Cmd": argv, "Env": list(env), "User": user, "WorkingDir": cwd}
        path = f"/containers/{container}/exec"
        with base.unsent():
            created, reply = await self.engine.request("POST", path, body)
        if created != 201:
            raise base.NotSent(f"{container} is not running")
        self.keep(token, reply["Id"])
        start = f"/exec/{reply['Id']}/start"
        return reply["Id"], *await self.engine.request("POST", start, {}, attach=True)

    async def capture(
        self, container: str, argv: list[str], user: str, seconds: float = 30
    ) -> None:
        writer = None
        try:
            async with asyncio.timeout(seconds):  # the exec's start counts as well
                _, reader, writer = await self._start(container, argv, user)
                async for _ in frames(reader):
                    pass
        except TimeoutError as error:
            raise base.RuntimeUnavailable(f"{argv[0]} did not end") from error
        finally:
            if writer is not None:
                writer.close()

    async def exec(self, instance_id: str, spec: base.ExecSpec) -> _Exec:
        with base.unsent():
            summary = await self._summary(instance_id)
        if summary is None:
            raise base.NotSent(f"{instance_id} is not running")
        container = summary["Id"]
        user = exec_as(summary["Labels"], spec.user)
        token = spec.env.get(base.EXEC_TOKEN, uuid4().hex)
        labelled = summary["Labels"].get(ENV, "{}")
        machine = json.loads(labelled) if spec.user == "agent" else {}
        sent = {"HOME": base.HOMES[spec.user]} | machine | spec.env
        env = {
            name: value for name, value in sent.items() if name not in base.PROXY_NAMES
        } | {base.EXEC_TOKEN: token}
        stdin = spec.stdin is not None
        exec_id, reader, writer = await self._start(
            container, launched(spec.argv, spec.user), user, spec.cwd,
            [f"{k}={v}" for k, v in env.items()], stdin, token,
        )  # fmt: skip
        if stdin:
            writer.write(spec.stdin)
            writer.write_eof()
        return _Exec(self, container, user, spec, exec_id, token, reader, writer)

    def kept(self, token: str) -> Path | None:
        named = token.isascii() and token.replace("_", "").isalnum()
        return self.execs / token if self.execs and named else None

    def keep(self, token: str, exec_id: str = "") -> None:
        """Keeps an exec's engine id under its token, or forgets it with none."""
        if (path := self.kept(token)) and exec_id:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            path.write_text(exec_id)
        elif path:
            path.unlink(missing_ok=True)

    async def end_orphan(self, instance_id: str, token: str) -> int | None:
        """The exit code of a command a dead hostboxd started, once the engine says
        its exec has ended, after a kill while it runs. None when no id was kept."""
        try:
            exec_id = (path := self.kept(token)) and path.read_text()
        except OSError:
            exec_id = None
        if not exec_id:
            return None
        view = _Exec.__new__(_Exec)
        view.runtime, view.exec_id, view.token = self, exec_id, token
        view.killed = False
        found, seen = await self.engine.request("GET", f"/exec/{exec_id}/json")
        unstarted = found == 200 and not seen["Running"] and seen["ExitCode"] is None
        if unstarted:  # made, and never started: no command to end, now or later
            pass
        elif (summary := await self._summary(instance_id)) is not None:
            view.seen = seen if found == 200 else {}
            said = view.seen.get("ProcessConfig", {}).get("user")
            view.container = summary["Id"]
            view.user = said or exec_as(summary["Labels"], "agent")
            await view.kill()
            found, seen = await self.engine.request("GET", f"/exec/{exec_id}/json")
        self.keep(token)
        code = seen.get("ExitCode") if found == 200 else None
        return 137 if code is None else code

    async def open_stream(
        self, instance_id: str, target: base.StreamTarget
    ) -> base.ByteStream:
        summary = await self._summary(instance_id)
        if summary is None:
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        tcp = isinstance(target, base.TcpPort)
        far = f"TCP:127.0.0.1:{target.port}" if tcp else f"UNIX-CONNECT:{target.path}"
        user = exec_as(summary["Labels"], "agent" if tcp else target.user)
        argv = ["socat", "-", far]
        _, framed, writer = await self._start(summary["Id"], argv, user, stdin=True)
        reader = asyncio.StreamReader()
        reader.set_transport(writer.transport)

        async def unframed() -> None:
            async for stream, data in frames(framed):
                reader.feed_data(data if stream == "stdout" else b"")
            reader.feed_eof()

        pump = asyncio.create_task(unframed())
        self._pumps.add(pump)
        pump.add_done_callback(self._pumps.discard)
        return reader, writer

    async def set_clocks(self) -> None:
        """A container has the host's clock."""

    async def mend_route(self) -> None:
        """The proxy's route out is the engine's, in rules only the engine puts back."""

    async def egress_counts(self) -> dict[tuple[str, str], int]:
        """What the proxy counted, read over its control channel."""
        if (rows := await self._ask_proxy(egress.COUNTS, "counts")) is None:
            raise base.RuntimeUnavailable("the proxy said no counts")
        return {(row["machine"], row["result"]): row["count"] for row in rows}

    async def egress_log(self, machine_id: str) -> dict | None:
        """None from a proxy that answers `log` with its counts, as an older does."""
        return await self._ask_proxy([*egress.CONTROL, "log", machine_id], "log")

    async def _ask_proxy(self, argv: list[str], key: str):
        _, reader, writer = await self._start(self.proxy, argv, PROXY)
        try:
            async with asyncio.timeout(30):
                said = [data async for kind, data in frames(reader) if kind == "stdout"]
            return json.loads(b"".join(said)).get(key)
        except (TimeoutError, ValueError, AttributeError) as error:
            why = f"the proxy gave no {key}: {error!r}"
            raise base.RuntimeUnavailable(why) from error
        finally:
            writer.close()

    async def list_foreign(self) -> list[base.ForeignInfo]:
        containers = await self._labelled("containers/json", INSTALL, INSTANCE)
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
