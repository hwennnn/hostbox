"""Simulate guests and inject failures for local runs and tests."""

import asyncio
import inspect
import json
import pickle
import posixpath
import re
import shlex
import signal
import socket
import struct
import time
import zlib
from base64 import b64encode
from collections.abc import AsyncIterator, Callable, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from hostbox import durable
from hostbox.desktop.rfb import Inbound, Refused
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.egress.proxy import Proxy
from hostbox.runtime import base, guest_files

COUNTER = 'i=0; while :; do i=$((i+1)); echo "$$ $i" >> /data/count; sleep 0.05; done'
EMPTIED = "env -i bash -c 'while :; do echo x >> /data/{}; sleep 0.05; done'"
HIDDEN_FILES = ("/data/child", "/data/grandchild", "/data/main")
# A command that leaves no process with its token: a child, a grandchild that its
# parent leaves, and the command itself, each with an empty environment.
HIDDEN = f"{EMPTIED.format('child')} & ({EMPTIED.format('grandchild')} &); \
exec {EMPTIED.format('main')}"
TRAP_TERM = (
    "trap 'touch /data/term; exit' TERM; touch /data/armed; "
    "while :; do sleep 0.05; done"
)
INTERLEAVED = "echo one; sleep 0.2; echo two >&2; sleep 0.2; echo three"
SPLIT_CHARACTER = r"printf '\xc3'; sleep 0.2; printf '\xa9'"
JUST_OVER_THE_HOLD = f"head -c {2**20 + 2**16} /dev/zero"
FLOOD = "yes"
WEB = "python3 -m http.server 8000"
LISTING = b"HTTP/1.0 200 OK\r\n\r\n<title>Directory listing for /</title>\n"
WRITES_THEN_EXITS = f"{JUST_OVER_THE_HOLD}; touch /data/written"
WRITES_THEN_HANGS = f"{WRITES_THEN_EXITS}; sleep 30"
SCRIPTED = {
    JUST_OVER_THE_HOLD: (("stdout", bytes(2**20)), ("stdout", bytes(2**16))),
    INTERLEAVED: (("stdout", b"one\n"), ("stderr", b"two\n"), ("stdout", b"three\n")),
    SPLIT_CHARACTER: (("stdout", b"\xc3"), ("stdout", b"\xa9")),
}
SCRIPTED[WRITES_THEN_EXITS] = SCRIPTED[JUST_OVER_THE_HOLD]
MARKS = {
    TRAP_TERM: "/data/armed",
    WRITES_THEN_EXITS: "/data/written",
    WRITES_THEN_HANGS: "/data/written",
}
DANGLING = ("|", "||", "&&", ">", "<")
DIRECTORIES = ("/", "/data", "/data/home", "/tmp", "/usr")
MOD_TIME = 1_800_000_000
JOBS = "/data/.hostbox/jobs"
EXIT_BYTES = len(b"255\n")
JOB_LOG_PAGE = 768 * 2**10
FILE_TYPE, DIR_BITS = 0o100000, 0o40755
SCREEN = "/run/hostbox-desktop/size"
HEARD = "/run/hostbox-desktop/heard"
# The key, pointer, clipboard, and resize messages of every connection, without the
# handshakes.
PRESSED = "/run/hostbox-desktop/pressed"
PAGE = "/run/hostbox-desktop/page"
TYPED = PAGE + "."  # and a ref: what was typed into it
TAB = PAGE + ".tab"  # the one open tab's id
# The stand-in broker's pages: url, title, snapshot, and where each ref leads.
PAGES = {
    b"signin": ("https://example.test/signin", "Sign in", (
        '- heading "Sign in"\n- textbox "Email" [e1]\n'
        '- textbox [e2] (password)\n- button "Next" [e3]\n'
    ), {"e1": b"signin", "e2": b"signin", "e3": b"home"}),
    b"home": ("https://example.test/", "Home", (
        '- heading "Welcome"\n- link "Sign out" [e4]\n'
    ), {"e4": b"signin"}),
    b"blank": ("about:blank", "", "", {}),
}  # fmt: skip
PIXEL = bytes((32, 24, 0, 1, 0, 255, 0, 255, 0, 255, 0, 8, 16, 0, 0, 0))
PAINTED = bytes((44, 62, 80, 0))


def _png(size: bytes) -> bytes:
    width, height = map(int, size.split())

    def chunk(kind, data):
        return (struct.pack(">I", len(data)) + kind + data
                + struct.pack(">I", zlib.crc32(kind + data)))

    header = struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0)
    pixels = zlib.compress(bytes((width + 1) * height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", pixels) + chunk(b"IEND", b""))


class Crashed(BaseException):
    """hostboxd dying at this point, which nothing in it may catch."""


@dataclass
class FaultPlan:
    """Choose where a test simulates a runtime failure or a daemon crash."""

    fail_next: set[str] = field(default_factory=set)
    crash_after: set[str] = field(default_factory=set)
    stop_restore: Literal["load", "removal"] | None = None
    unavailable: str | None = None

    def reach(self, step: Literal["load", "removal"]) -> None:
        if self.stop_restore == step:
            self.stop_restore = None
            raise Crashed(step)


KILLED = base.ExitStatus(137, 9, False, False)
TIMED_OUT = base.ExitStatus(124, None, True, False)


MIB = 2**20
ZERO_BLOCK = bytes(MIB)


@dataclass(frozen=True)
class _ZeroFile:
    """The fake stores a zero prefix by length, even across snapshots."""

    size: int
    tail: bytes = b""

    def __len__(self) -> int:
        return self.size + len(self.tail)

    def __add__(self, data: bytes) -> "_ZeroFile":
        return _ZeroFile(self.size, self.tail + data)

    def page(self, start: int, limit: int) -> bytes:
        zeros = min(limit, max(0, self.size - start))
        offset = max(0, start - self.size)
        return ZERO_BLOCK[:zeros] + self.tail[offset : offset + limit - zeros]


type _Content = bytes | _ZeroFile


@dataclass
class _Process:
    stdout: _Content = b""
    stderr: bytes = b""
    stop: Callable[[], object] = lambda: None
    status: base.ExitStatus | None = None
    ended: asyncio.Event = field(default_factory=asyncio.Event)
    parts: tuple[tuple[Literal["stdout", "stderr"], _Content], ...] = ()
    saved: Future[None] | None = None
    stopped: bool = False

    def end(self, status: base.ExitStatus) -> None:
        if self.status is None:
            stopped = self.stop()
            self.saved = stopped if isinstance(stopped, Future) else None
            self.status = status
            self.ended.set()

    def output(self) -> AsyncIterator[tuple[Literal["stdout", "stderr"], bytes]]:
        return self.output_prefix(None)

    async def output_prefix(
        self, limit: int | None
    ) -> AsyncIterator[tuple[Literal["stdout", "stderr"], bytes]]:
        """Read at most limit bytes per stream, or all bytes for streaming."""
        await self.ended.wait()
        if self.stopped:
            return
        parts = self.parts or (("stdout", self.stdout), ("stderr", self.stderr))
        remaining = {"stdout": limit, "stderr": limit}
        for stream, data in parts:
            room = remaining[stream]
            size = len(data)
            if room is not None:
                size = min(size, room)
                remaining[stream] = room - size
            if isinstance(data, _ZeroFile):
                # A disconnect can start a second drain after kill().
                for start in range(0, size, MIB):
                    await asyncio.sleep(0)
                    if self.stopped:
                        return
                    yield stream, data.page(start, min(MIB, size - start))
            else:
                yield stream, data[:size]

    async def wait(self) -> base.ExitStatus:
        await self.ended.wait()
        if self.saved is not None:
            await asyncio.shield(asyncio.wrap_future(self.saved))
        return self.status

    async def kill(self) -> None:
        self.stopped = isinstance(self.stdout, _ZeroFile) or any(
            isinstance(data, _ZeroFile) for _, data in self.parts
        )
        self.end(KILLED)
        await self.wait()


def _finished(code: int, stdout=b"", stderr=b"", oom_killed=False) -> _Process:
    process = _Process(stdout, stderr)
    process.end(base.ExitStatus(code, 9 if oom_killed else None, False, oom_killed))
    return process


class _Web(asyncio.Protocol):
    """A page while WEB runs, and a closed connection when nothing listens."""

    def __init__(self, listening: bool) -> None:
        self.listening = listening

    def connection_made(self, transport) -> None:
        self.transport = transport
        if not self.listening:
            transport.close()

    def data_received(self, data: bytes) -> None:
        if data.endswith(b"\r\n\r\n"):
            self.transport.write(LISTING)
            self.transport.close()


class _Heard(Inbound):
    def __init__(self, answer: Callable[[str, bytes], None]) -> None:
        super().__init__()
        self.answer = answer

    def passed(self, message: bytes, may_act: bool) -> bytes:
        stage, kept = self.stage, super().passed(message, may_act)
        self.answer(stage, message)
        return kept


class _Vnc(asyncio.Protocol):
    """The screen's VNC server: it keeps what it heard, and answers as Xvnc
    does with no password, a screen of one colour to every whole update asked.
    Stopping the screen ends its connections."""

    def __init__(self, memory: "_Memory") -> None:
        self.viewers, self.tmp = memory.viewers, memory.tmp
        self.heard = _Heard(self.answer)

    def connection_made(self, transport) -> None:
        self.transport = transport
        self.viewers.append(transport)
        transport.write(b"RFB 003.008\n")

    def connection_lost(self, exc) -> None:
        self.viewers.remove(self.transport)

    def data_received(self, data: bytes) -> None:
        self.tmp[HEARD] = self.tmp.get(HEARD, b"") + data
        try:
            self.heard and self.heard.feed(data, True)
        except Refused:
            self.heard = None

    def answer(self, stage: str, message: bytes) -> None:
        w, h = map(int, self.tmp.get(SCREEN, b"0 0").split())
        if stage == "messages" and message[0] in (4, 5, 6, 251, 255):
            self.tmp[PRESSED] = self.tmp.get(PRESSED, b"") + message
        match stage, message[:2]:
            case "version", _:
                self.transport.write(b"\x01\x01")
            case "security", _:
                self.transport.write(b"\0\0\0\0")
            case "init", _:
                init = struct.pack(">HH16sI", w, h, PIXEL, 7)
                self.transport.write(init + b"hostbox")
            case "messages", b"\x03\x00":
                head = struct.pack(">BxHHHHHi", 0, 1, 0, 0, w, h, 0)
                self.transport.write(head + PAINTED * (w * h))


def _is_mib(size: str) -> bool:
    return size.endswith("M") and size[:-1].isdecimal()


class _SizeError(Exception):
    """Reject a size before launch, even inside a job wrapper."""


def _mib(size: str) -> int:
    # Bound both integer conversion and the signed byte count used by len().
    digits = size[:-1].lstrip("0") or "0"
    if len(digits) > 12:
        raise _SizeError
    return int(digits)


def _zeros(size: str) -> _Content:
    length = _mib(size) * MIB
    return ZERO_BLOCK[:length] if length <= MIB else _ZeroFile(length)


def _at(spec: base.ExecSpec, path: str) -> str:
    return posixpath.normpath(posixpath.join(spec.cwd, path))


@dataclass
class _Disk:
    install_id: str
    size_gib: int
    files: dict[str, _Content] = field(default_factory=dict)
    modes: dict[str, int] = field(default_factory=dict)
    links: dict[str, str] = field(default_factory=dict)
    job_locks: bool = True

    def recover_jobs(self, known: Iterable[str]) -> None:
        """Restore job markers from memory and from older fake disk layouts."""
        # Unpickling skips __init__. The oldest disks had neither locks nor PIDs.
        legacy = "job_locks" not in vars(self)
        started = set(known)
        evidence = re.compile(rf"{re.escape(JOBS)}/([^./][^/]*)/(log|exit)")
        for path in self.files:
            match = evidence.fullmatch(path)
            if not match:
                continue
            job, record = match.groups()
            folder = f"{JOBS}/{job}"
            if f"{folder}/pid" in self.files:
                continue
            # An earlier upgrade recovered locks but left out the PID file.
            locked = f"{folder}/lock" in self.files
            if not legacy and not locked:
                continue
            ended = self.files.get(f"{folder}/exit", b"")
            if ended:
                if not isinstance(ended, _ZeroFile) and re.fullmatch(
                    rb"[0-9]{1,3}\n?", ended
                ):
                    started.add(job)
            elif record == "log":
                # A lost job can have only its log and client-generated ID left.
                if locked or re.fullmatch(r"job_[0-9a-f]{12}", job):
                    started.add(job)

        for job in started:
            folder = f"{JOBS}/{job}"
            self.files.setdefault(f"{folder}/lock", b"")
            # A retry only checks existence. A legacy disk may have no free
            # bytes beyond the live jobs' exit records. Keep real PIDs in memory.
            self.files.setdefault(f"{folder}/pid", b"")
        self.job_locks = True


def _written(disk: _Disk) -> int:
    return sum(map(len, disk.files.values()))


@dataclass
class _Memory:
    running: dict[int, str] = field(default_factory=dict)
    counts: dict[int, int] = field(default_factory=dict)
    tokens: dict[int, str | None] = field(default_factory=dict)
    tmp: dict[str, _Content] = field(default_factory=dict)
    viewers: list[asyncio.Transport] = field(default_factory=list)
    jobs: dict[str, int] = field(default_factory=dict)
    clock_behind: float = 0.0
    clock_stopped_at: float | None = None

    def next_pid(self) -> int:
        return max(self.counts, default=1) + 1

    def __getstate__(self) -> dict[str, object]:
        return self.__dict__ | {"viewers": []}  # a viewer's connection dies with it


@dataclass
class _Instance:
    install_id: str
    spec: base.InstanceSpec
    status: base.InstanceStatus
    memory: _Memory
    processes: list[_Process] = field(default_factory=list)

    def __getstate__(self) -> dict[str, object]:
        return self.__dict__ | {"processes": []}

    def end_processes(self) -> None:
        for process in self.processes:
            process.end(KILLED)


@dataclass
class FakeHost:
    """Share simulated host resources across runtime restarts."""

    disks: dict[str, _Disk] = field(default_factory=dict)
    instances: dict[str, _Instance] = field(default_factory=dict)
    images: dict[str, _Instance] = field(default_factory=dict)
    snapshots: dict[str, _Disk] = field(default_factory=dict)
    hollow: dict[str, int] = field(default_factory=dict)  # copy gone: bytes held


def _with_faults(cls: type) -> type:
    def faulted(name, method):
        signature = inspect.signature(method)

        async def call(self, *args, **kwargs):
            bound = signature.bind(self, *args, **kwargs)
            bound.apply_defaults()
            received = {k: v for k, v in bound.arguments.items() if k != "self"}
            if self.recording:
                self.calls.append((name, received))
            if self.faults.unavailable is not None:
                raise base.RuntimeUnavailable(self.faults.unavailable)
            if name in self.faults.fail_next:
                self.faults.fail_next.remove(name)
                raise base.RuntimeUnavailable(f"fault plan failed {name}")
            try:
                result = await method(self, *args, **kwargs)
            finally:
                if not name.startswith("list_") and (saving := self._save()):
                    await asyncio.shield(asyncio.wrap_future(saving))
            if name in self.faults.crash_after:
                self.faults.crash_after.remove(name)
                raise Crashed(name)
            return result

        return call

    for name, method in inspect.getmembers(cls, inspect.iscoroutinefunction):
        setattr(cls, name, faulted(name, method))
    return cls


@_with_faults
class FakeRuntime:
    """Simulate machines and a small command set without executing guest code."""

    kind = "fake"
    templates_in_data = True

    def __init__(
        self,
        capabilities: Capabilities,
        install_id: str,
        host: FakeHost | None = None,
        templates: Iterable[Template] = (),
        state_dir: Path | None = None,
        recording: bool = True,
    ) -> None:
        self.install_id = install_id
        self.faults = FaultPlan()
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.recording = recording
        self._capabilities = capabilities
        self._state = state_dir and state_dir / "host.pickle"
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="hostbox-state")
        self._last: tuple[bytes, Future[None]] | None = None
        self._host = host or self._load()
        self._recover_jobs()
        self.templates = list(templates)
        self.proxy = Proxy()

    def _recover_jobs(self) -> None:
        jobs: dict[str, set[str]] = {}
        for table in (self._host.instances, self._host.images):
            for instance in self._mine(table).values():
                known = jobs.setdefault(instance.spec.machine_id, set())
                known.update(instance.memory.jobs)
        for machine, disk in self._mine(self._host.disks).items():
            disk.recover_jobs(jobs.get(machine, ()))
        for snapshot in self._mine(self._host.snapshots).values():
            snapshot.recover_jobs(())

    def _load(self) -> FakeHost:
        if self._state and self._state.exists():
            return pickle.loads(self._state.read_bytes())
        return FakeHost()

    def _save(self) -> Future[None] | None:
        """The host as it is now, written on a thread of one in the order asked, so
        no sync holds the event loop and an older copy never lands after a newer.
        A caller that is cancelled while it waits still has its copy written. A
        copy the same as the last one asked for, unless that write failed, is not
        written again: its caller waits for that one."""
        if not self._state:
            return None
        data, last = pickle.dumps(self._host), self._last
        failed = last and last[1].done() and last[1].exception()
        if last is None or last[0] != data or failed:
            self._last = (data, self._writer.submit(self._keep, data))
        return self._last[1]

    def _keep(self, data: bytes) -> None:
        assert self._state
        self._state.parent.mkdir(exist_ok=True)
        durable.write(self._state, data)

    def capabilities(self) -> Capabilities:
        return self._capabilities

    async def list_templates(self) -> list[Template]:
        return list(self.templates)

    async def remove_template(self, template_id: str, digest: str) -> int:
        gone = (template_id, digest)
        self.templates = [x for x in self.templates if (x.id, x.digest) != gone]
        return 0

    def lose_every_instance(self) -> None:
        for instance in self._host.instances.values():
            instance.end_processes()
        self._host.instances.clear()
        if saving := self._save():
            saving.result()

    def die(self, instance_id: str, reason: str = "exited") -> None:
        instance = self._host.instances[instance_id]
        instance.end_processes()
        instance.status = replace(instance.status, phase="exited", exit_reason=reason)

    def _mine[T](self, table: dict[str, T]) -> dict[str, T]:
        return {k: v for k, v in table.items() if v.install_id == self.install_id}

    def _refuse_foreign(self, machine_id: str, *others: _Instance | None) -> None:
        host = self._host
        held = (host.disks.get(machine_id), host.images.get(machine_id), *others)
        if any(item and item.install_id != self.install_id for item in held):
            raise base.DiskBusy(machine_id)

    async def ensure_disk(
        self, machine_id: str, size_gib: int, source: base.SnapshotRef | None
    ) -> None:
        self._refuse_foreign(machine_id)
        saved = self._mine(self._host.snapshots)
        lost = source not in saved or source in self._host.hollow
        if source and lost and machine_id not in self._host.disks:
            raise base.DiskMissing(machine_id)
        new = deepcopy(saved.get(source, _Disk(self.install_id, size_gib)))
        self._host.disks.setdefault(machine_id, replace(new, size_gib=size_gib))

    async def remove_disk(self, machine_id: str) -> None:
        if machine_id in self._mine(self._host.disks):
            instances = self._mine(self._host.instances).values()
            if any(i.spec.machine_id == machine_id for i in instances):
                raise base.DiskBusy(machine_id)
            del self._host.disks[machine_id]

    async def list_disks(self) -> list[base.DiskInfo]:
        disks = self._mine(self._host.disks)
        return [base.DiskInfo(id, d.size_gib * 2**30) for id, d in disks.items()]

    async def measure_disks(self) -> dict[str, int]:
        disks = self._mine(self._host.disks).items()
        return {id: _written(d) for id, d in disks}

    async def plant_snapshot(self, snapshot_id: str) -> None:
        self._host.snapshots[snapshot_id] = _Disk(self.install_id, 1)

    async def save_snapshot(self, machine_id: str, snapshot_id: str) -> int:
        if snapshot_id not in self._mine(self._host.snapshots):
            self._refuse_foreign(machine_id, self._host.snapshots.get(snapshot_id))
            if machine_id not in self._mine(self._host.disks):
                raise base.DiskMissing(machine_id)
            instances = self._mine(self._host.instances).values()
            if any(i.spec.machine_id == machine_id for i in instances):
                raise base.DiskBusy(machine_id)
            self._host.snapshots[snapshot_id] = deepcopy(self._host.disks[machine_id])
        return _written(self._host.snapshots[snapshot_id])

    async def remove_snapshot(self, snapshot_id: str) -> None:
        if snapshot_id in self._mine(self._host.snapshots):
            del self._host.snapshots[snapshot_id]
            self._host.hollow.pop(snapshot_id, None)

    async def list_snapshots(self) -> list[base.SnapshotInfo]:
        mine = self._mine(self._host.snapshots).items()
        hollow = self._host.hollow
        return [
            base.SnapshotInfo(id, hollow.get(id, _written(d)), id not in hollow)
            for id, d in mine
        ]

    async def ensure_instance(self, spec: base.InstanceSpec) -> base.InstanceStatus:
        instances = self._host.instances
        self._refuse_foreign(spec.machine_id, instances.get(spec.instance_id))
        machines = {i.spec.machine_id: id for id, i in instances.items()}
        if machines.get(spec.machine_id, spec.instance_id) != spec.instance_id:
            raise base.DiskBusy(spec.machine_id)
        if spec.machine_id not in self._host.disks:
            raise base.DiskMissing(spec.machine_id)
        if spec.instance_id not in instances:
            image = self._mine(self._host.images).get(spec.machine_id)
            if spec.restore and image is None:
                raise base.ImageMissing(spec.machine_id)
            phase = "starting" if spec.restore else "ready"
            status = base.InstanceStatus(
                spec.instance_id, spec.machine_id, phase, None, datetime.now(UTC)
            )
            memory = deepcopy(image.memory) if spec.restore else _Memory()
            if memory.clock_stopped_at is not None:
                memory.clock_behind += time.time() - memory.clock_stopped_at
                memory.clock_stopped_at = None
            instance = _Instance(self.install_id, spec, status, memory)
            instances[spec.instance_id] = instance
            if spec.restore:
                self.faults.reach("load")
        instance = instances[spec.instance_id]
        if instance.status.phase == "starting":
            if spec.machine_id in self._mine(self._host.images):
                del self._host.images[spec.machine_id]
            self.faults.reach("removal")
            instance.memory.clock_behind = 0.0
            instance.status = replace(instance.status, phase="ready")
            self._tick(instance)
        self._send_policy()
        return instance.status

    async def update_egress(self, instance_id: str, network: base.NetworkSpec) -> None:
        instance = self._mine(self._host.instances).get(instance_id)
        if instance is None or instance.status.phase != "ready":
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        instance.spec = replace(instance.spec, network=network)
        self._send_policy()

    async def destroy_instance(self, instance_id: str, grace_seconds: int = 0) -> None:
        instance = self._mine(self._host.instances).get(instance_id)
        if instance is None:
            return
        traps = TRAP_TERM in instance.memory.running.values()
        if grace_seconds > 0 and traps and instance.status.phase == "ready":
            self._write(instance, "/data/term", b"")
        instance.end_processes()
        del self._host.instances[instance_id]
        self._send_policy()

    def _send_policy(self) -> None:
        """A machine with hosts reaches the proxy from the pair ("proxy", its id)."""
        self.proxy.set_policy([
            {"local": "proxy", "peer": i.spec.machine_id,
             "machine": i.spec.machine_id, "hosts": list(i.spec.network.hosts)}
            for i in self._mine(self._host.instances).values()
            if isinstance(i.spec.network, base.ProxyOnly)
        ])  # fmt: skip

    async def set_clocks(self) -> None:
        """A fake guest's clock is set before it is ready, and the set never fails."""

    async def mend_route(self) -> None:
        """A fake proxy has no route out."""

    async def egress_counts(self) -> dict[tuple[str, str], int]:
        self._send_policy()
        return {(c["machine"], c["result"]): c["count"] for c in self.proxy.counts()}

    async def egress_log(self, machine_id: str) -> dict | None:
        return self.proxy.log(machine_id)

    async def list_instances(self) -> list[base.InstanceStatus]:
        return [i.status for i in self._mine(self._host.instances).values()]

    async def suspend_instance(self, instance_id: str) -> None:
        if not self._capabilities.suspend:
            raise base.Unsupported("suspend")
        instance = self._mine(self._host.instances).get(instance_id)
        if instance is not None:
            self._refuse_foreign(instance.spec.machine_id)
            instance.status = replace(instance.status, phase="exited")
            memory = replace(deepcopy(instance.memory), clock_stopped_at=time.time())
            self._host.images[instance.spec.machine_id] = replace(
                instance, memory=memory, processes=[]
            )

    async def remove_image(self, machine_id: str) -> None:
        if machine_id in self._mine(self._host.images):
            del self._host.images[machine_id]

    async def list_images(self) -> list[base.ImageInfo]:
        return [
            base.ImageInfo(id, i.spec.run, i.spec.mem_mib * 2**20)
            for id, i in self._mine(self._host.images).items()
        ]

    async def exec(self, instance_id: str, spec: base.ExecSpec) -> _Process:
        instance = self._mine(self._host.instances).get(instance_id)
        if instance is None or instance.status.phase != "ready":
            raise base.NotSent(f"{instance_id} is not running")
        self._tick(instance)
        try:
            return self._run(instance, spec)
        except _SizeError:
            return _finished(1, stderr=b"No space left on device: size too large")

    async def open_stream(
        self, instance_id: str, target: base.StreamTarget
    ) -> base.ByteStream:
        instance = self._mine(self._host.instances).get(instance_id)
        if instance is None or instance.status.phase != "ready":
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        listening = WEB in instance.memory.running.values()
        ours, theirs = socket.socketpair()
        web = _Web(listening and target == base.TcpPort(8000))
        if target == base.VNC and SCREEN in instance.memory.tmp:
            web = _Vnc(instance.memory)
        await asyncio.get_running_loop().connect_accepted_socket(lambda: web, theirs)
        return await asyncio.open_connection(sock=ours)

    async def stats(self, instance_id: str) -> base.Stats:
        instance = self._mine(self._host.instances).get(instance_id)
        if instance is None or instance.status.phase != "ready":
            raise base.RuntimeUnavailable(f"{instance_id} is not running")
        memory, disk = instance.memory, self._host.disks[instance.spec.machine_id]
        return base.Stats(
            cpu_seconds=sum(memory.counts.values()) * 0.05,
            mem_bytes=sum(map(len, memory.tmp.values())),
            mem_limit_bytes=instance.spec.mem_mib * 2**20,
            pids=1 + len(memory.running),
            disk_used_bytes=sum(map(len, disk.files.values())),
        )

    def _tick(self, instance: _Instance) -> None:
        memory = instance.memory
        for pid, script in memory.running.items():
            if script == COUNTER:
                memory.counts[pid] += 1
                line = f"{pid} {memory.counts[pid]}\n".encode()
                self._write(instance, "/data/count", line, append=True)
            elif script == HIDDEN:
                for path in HIDDEN_FILES:
                    self._write(instance, path, b"x\n", append=True)

    def _files_at(self, instance: _Instance, path: str) -> dict[str, _Content] | None:
        if path.startswith("/data/"):
            return self._host.disks[instance.spec.machine_id].files
        volatile = path.startswith(("/tmp/", "/run/"))
        return instance.memory.tmp if volatile else None

    def _write(
        self, instance: _Instance, path: str, data: _Content, *, append: bool = False
    ) -> _Process:
        files = self._files_at(instance, path)
        if files is None:
            return _finished(1, stderr=b"Read-only file system")
        if files is instance.memory.tmp:
            limit = instance.spec.mem_mib * MIB
        else:
            limit = self._host.disks[instance.spec.machine_id].size_gib * 2**30
            # Running jobs still need an exit record. Derive the reservation
            # from live PIDs so it survives restart and ends with the process.
            memory = instance.memory
            live = sum(pid in memory.running for pid in memory.jobs.values())
            limit -= live * EXIT_BYTES
        old = files.get(path, b"")
        used = sum(map(len, files.values())) - (0 if append else len(old))
        if len(data) > limit - used:
            return _finished(1, stderr=b"No space left on device")
        files[path] = old + data if append else data
        return _finished(0)

    def _run(self, instance: _Instance, spec: base.ExecSpec) -> _Process:
        match spec.argv:
            case ["bash" | "sh", "-c" | "-lc", line] | [
                "bash" | "sh", "-c" | "-lc", "--", line,
            ]:  # fmt: skip
                return self._run_line(instance, spec, line)
            case words:
                return self._run_words(instance, spec, words)

    def _run_line(
        self, instance: _Instance, spec: base.ExecSpec, line: str
    ) -> _Process:
        if line in MARKS:
            self._write(instance, MARKS[line], b"")
        if line in SCRIPTED:
            return replace(_finished(0), parts=SCRIPTED[line])
        if line in (COUNTER, HIDDEN, TRAP_TERM, FLOOD, WRITES_THEN_HANGS, WEB):
            memory = instance.memory
            pid = memory.next_pid()
            memory.counts[pid] = 0
            memory.running[pid] = line
            memory.tokens[pid] = spec.env.get(base.EXEC_TOKEN)

            def stop() -> Future[None] | None:
                memory.running.pop(pid, None)
                return self._save()

            parts = SCRIPTED[JUST_OVER_THE_HOLD] if line == WRITES_THEN_HANGS else ()
            process = _Process(stop=stop, parts=parts)
            instance.processes.append(process)
            loop = asyncio.get_running_loop()
            loop.call_later(spec.timeout_seconds, process.end, TIMED_OUT)
            return process

        try:
            words = shlex.split(line)
        except ValueError as error:
            return _finished(2, stderr=f"bash: {error}\n".encode())
        match words:
            case []:
                return _finished(0)
            case [*_, last] if last in DANGLING:
                return _finished(2, stderr=b"bash: syntax error\n")
            case ["echo", *text, ">", path]:
                data = f"{' '.join(text)}\n".encode()
                return self._write(instance, _at(spec, path), data)
            case ["cat", ">" | ">>" as how, path]:
                path = _at(spec, path)
                return self._write(
                    instance, path, spec.stdin or b"", append=how == ">>"
                )
            case ["head", "-c", size, "/dev/zero", ">", path] if _is_mib(size):
                return self._write(instance, _at(spec, path), _zeros(size))
            case ["head", "-c", size, "/dev/zero", "|", "tail", ">", "/dev/null"] if (
                _is_mib(size)
            ):
                too_big = _mib(size) > instance.spec.mem_mib
                return _finished(137, oom_killed=True) if too_big else _finished(0)
            case _:
                return self._run_words(instance, spec, words)

    def _run_words(
        self, instance: _Instance, spec: base.ExecSpec, words: list[str]
    ) -> _Process:
        def read(path: str) -> _Content | None:
            return (self._files_at(instance, path) or {}).get(path)

        match words:
            case ["bash", "-c", guest_files.SCRIPT, _, op, *args]:
                return self._file_helper(instance, spec, op, args)
            case ["hostbox-job", *job_words]:
                return self._job_helper(instance, spec, job_words)
            case ["hostbox-desktop", "browser", *args] if spec.user == "desktop":
                return self._browser(instance.memory, args, spec.stdin)
            case ["hostbox-desktop", *args]:
                return self._desktop(instance.memory, spec, args)
            case ["xdotool", *_]:
                drawn = spec.user == "desktop" and SCREEN in instance.memory.tmp
                return _finished(0 if drawn else 1)
            case [*_, base.END_INPUT, pattern] if spec.user == "desktop":
                memory = instance.memory
                for pid, line in list(memory.running.items()):
                    if re.search(pattern, line):
                        memory.running.pop(pid)
                return _finished(0)
            case [*_, base.KILL_BY_TOKEN, token]:
                memory = instance.memory
                for pid in [p for p, t in memory.tokens.items() if t == token]:
                    memory.running.pop(pid, None)
                return _finished(0)
            case ["true"] | ["sync"]:
                return _finished(0)
            case ["uname", "-a"]:
                return _finished(0, b"Linux fake\n")
            case ["test", "-d", path]:
                return _finished(0 if path in DIRECTORIES else 1)
            case ["test", "-L", path]:
                return _finished(0 if path in self._links(instance) else 1)
            case ["ln", "-s", target, path]:
                self._links(instance)[_at(spec, path)] = target
                return _finished(0)
            case ["head", "-c", size, "/dev/zero"] if _is_mib(size):
                return _finished(0, _zeros(size))
            case ["cat"]:
                return _finished(0, spec.stdin or b"")
            case ["cat", "/proc/mounts"]:
                return _finished(0, b"rootfs / ext4 ro,relatime 0 0\n")
            case ["cat", path]:
                data = read(_at(spec, path))
                if data is None:
                    return _finished(1, stderr=b"No such file or directory")
                return _finished(0, data)
            case ["rm", path]:
                gone = (self._files_at(instance, _at(spec, path)) or {}).pop(
                    _at(spec, path), None
                )
                return _finished(1 if gone is None else 0)
            case ["touch" | "/usr/bin/touch", path]:
                path = _at(spec, path)
                return self._write(instance, path, read(path) or b"")
            case ["echo", *text]:
                return _finished(0, f"{' '.join(text)}\n".encode())
            case ["fallocate", "-l", size, path] if _is_mib(size):
                return self._write(instance, _at(spec, path), _zeros(size))
            case ["date", "+%s.%N"]:
                now = time.time() - instance.memory.clock_behind
                return _finished(0, f"{now:.9f}\n".encode())
            case ["pwd"]:
                return _finished(0, f"{spec.cwd}\n".encode())
            case ["id", "-un"]:
                return _finished(0, f"{spec.user}\n".encode())
            case ["printenv", name]:
                machine = instance.spec.env if spec.user == "agent" else {}
                value = (machine | spec.env).get(name)
                found = value is not None
                return _finished(0, f"{value}\n".encode()) if found else _finished(1)
            case _:
                return _finished(127, stderr=b"command not found")

    def _desktop(self, memory: _Memory, spec: base.ExecSpec, args: list[str]):
        tmp = memory.tmp
        if spec.user != "desktop":
            return _finished(2, stderr=b"hostbox-desktop: run it as desktop\n")
        match args, SCREEN in tmp:
            case ["status"], True:
                return _finished(0, tmp[SCREEN])
            case ["screenshot"], True:
                return _finished(0, _png(tmp[SCREEN]))
            case ["stop"], _:
                tmp.pop(SCREEN, None), tmp.pop(PAGE, None)
                for viewer in memory.viewers:
                    viewer.close()
                return _finished(0)
            case [width, height], running:  # a running screen's browser runs
                tmp[SCREEN] = tmp[SCREEN] if running else f"{width} {height}\n".encode()
                return _finished(0)
        return _finished(3 if SCREEN in tmp else 1, stderr=b"hostbox-desktop: no\n")

    def _browser(self, memory: _Memory, args: list[str], stdin) -> _Process:
        if SCREEN not in memory.tmp:
            return _finished(1, stderr=b"hostbox-desktop: no screen\n")
        url, title, snapshot, leads = PAGES[memory.tmp.get(PAGE, b"signin")]
        tab = {"id": memory.tmp.get(TAB, b"t1").decode(), "url": url, "title": title,
               "current": True}  # fmt: skip
        match args:
            case ["snapshot"]:
                for ref in leads:
                    if typed := memory.tmp.get(TYPED + ref):
                        shown = f"[{ref}]: {json.dumps(typed.decode())}\n"
                        snapshot = snapshot.replace(f"[{ref}]\n", shown)
                said = {"url": url, "title": title, "snapshot": snapshot, "tabs": [tab]}
                return _finished(0, json.dumps(said).encode())
            case ["navigate"]:
                went = next((k for k, v in PAGES.items() if v[0].encode() == stdin), 0)
                memory.tmp[PAGE] = went or memory.tmp.get(PAGE, b"signin")
                title = PAGES[went][1] if went else ""
                said = {"url": stdin.decode(), "title": title, "loading": not went}
                return _finished(0, json.dumps(said).encode())
            case ["click", ref] if ref in leads:
                memory.tmp[PAGE] = leads[ref]
                return _finished(0)
            case ["type", ref] if ref in leads and stdin:
                memory.tmp[TYPED + ref] = stdin
                return _finished(0)
            case ["press", _]:
                return _finished(0)
            case ["tab", "select" | "close" as action, id] if id == tab["id"]:
                if action == "close":  # the last tab: a blank one opens
                    tab["id"] = f"t{int(id[1:]) + 1}"
                    tab |= {"url": "about:blank", "title": ""}
                    memory.tmp[TAB], memory.tmp[PAGE] = tab["id"].encode(), b"blank"
                return _finished(0, json.dumps({"tabs": [tab]}).encode())
        return _finished(4, stderr=b"hostbox-desktop: no such ref\n")

    def _links(self, instance: _Instance) -> dict[str, str]:
        return self._host.disks[instance.spec.machine_id].links

    def _bits(self, instance: _Instance, path: str) -> int:
        modes = self._host.disks[instance.spec.machine_id].modes
        return FILE_TYPE | modes.get(path, 0o644)

    def _is_folder(self, instance: _Instance, path: str) -> bool:
        files = self._files_at(instance, f"{path}/") or {}
        return path in DIRECTORIES or any(p.startswith(f"{path}/") for p in files)

    def _listing(self, instance: _Instance, path: str) -> bytes:
        files = self._files_at(instance, f"{path}/") or {}
        names = {
            p[len(path) + 1 :].partition("/")[0]
            for p in files
            if p.startswith(f"{path}/")
        }
        lines = []
        for name in sorted(names):
            at = f"{path}/{name}"
            kind, bits = (
                ("f", self._bits(instance, at)) if at in files else ("d", DIR_BITS)
            )
            size = len(files.get(at, b""))
            lines.append(f"{kind} {bits & 0o7777:o} {size} {MOD_TIME}.5 {name}\0")
        return "".join(lines).encode()

    def _file_helper(
        self, instance: _Instance, spec: base.ExecSpec, op: str, args: list[str]
    ) -> _Process:
        path = _at(spec, args[0])
        if op not in ("look", "read"):
            return self._file_write(instance, spec, op, path, args[1:])
        path = self._links(instance).get(path, path)
        data = (self._files_at(instance, path) or {}).get(path)
        if self._is_folder(instance, path):
            if op == "read":
                return _finished(guest_files.SPECIAL)
            head = f"{DIR_BITS:x} 4096 {MOD_TIME}\n".encode()
            return _finished(0, head + self._listing(instance, path))
        if path.startswith("/dev/"):
            return _finished(guest_files.SPECIAL)
        if data is None:
            return _finished(guest_files.MISSING)
        head = f"{self._bits(instance, path):x} {len(data)} {MOD_TIME}\n".encode()
        small = op == "read" or len(data) <= int(args[1])
        if small and isinstance(data, _ZeroFile):
            return replace(_finished(0), parts=(("stdout", head), ("stdout", data)))
        return _finished(0, head + data if small else head)

    def _job_helper(
        self, instance: _Instance, spec: base.ExecSpec, words: list[str]
    ) -> _Process:
        memory = instance.memory
        files = self._host.disks[instance.spec.machine_id].files

        def state(job: str) -> str:
            ended = files.get(f"{JOBS}/{job}/exit")
            if isinstance(ended, _ZeroFile):
                ended = None
            alive = "running" if memory.jobs.get(job) in memory.running else "lost"
            return f"{job} {f'exited({int(ended)})' if ended else alive}\n"

        match words:
            case ["ls"]:
                lock_path = re.compile(rf"{re.escape(JOBS)}/([^./][^/]*)/lock")
                found = sorted(
                    match[1] for path in files if (match := lock_path.fullmatch(path))
                )
                return _finished(0, "".join(map(state, found)).encode())
            case ["start", job, "--", *command]:
                folder = f"{JOBS}/{job}"
                # A bare lock can be left by an interrupted start. A process or
                # output means the command ran, even if no PID file survived.
                lock = f"{folder}/lock"
                if job in memory.jobs or f"{folder}/pid" in files:
                    files.setdefault(lock, b"")
                    return _finished(0, state(job).encode())
                if f"{folder}/log" in files or f"{folder}/exit" in files:
                    if lock not in files:
                        return _finished(44)
                    return _finished(0, state(job).encode())
                env = {k: v for k, v in spec.env.items() if k != base.EXEC_TOKEN}
                asked = replace(spec, argv=command, env=env, timeout_seconds=86400)
                pid = memory.next_pid()
                # Reserve both markers before the command can fill the disk.
                pid_path = f"{folder}/pid"
                marker = b"%d\n" % pid
                reserved = self._write(instance, pid_path, marker + bytes(EXIT_BYTES))
                if reserved.status.exit_code:
                    return reserved
                before = len(instance.processes)
                owned = lock not in files
                files.setdefault(lock, b"")
                try:
                    run = self._run(instance, asked)
                except BaseException:
                    files.pop(pid_path, None)
                    if owned:
                        files.pop(lock, None)
                    # Launch may have registered a process before raising.
                    if len(instance.processes) > before:
                        memory.tokens.pop(pid, None)
                        memory.counts.pop(pid, None)
                        instance.processes.pop().end(KILLED)
                    raise
                files[pid_path] = marker
                if run.status is None:
                    memory.jobs[job] = pid
                else:
                    files[f"{folder}/exit"] = b"%d\n" % run.status.exit_code
                log = f"{folder}/log"
                wrote = self._write(instance, log, run.stdout + run.stderr)
                if wrote.status.exit_code:
                    files[log] = b""
                    self._write(instance, log, wrote.stderr)
                    if run.status is not None:
                        files[f"{folder}/exit"] = b"1\n"
            case ["kill", _, name] if not hasattr(signal, f"SIG{name}"):
                return _finished(45)
            case [_, job, *_] if f"{JOBS}/{job}/lock" not in files:
                return _finished(44)
            case ["logs", job, place] if place[0] == "+":
                first = int(place) - 1
                log = files.get(f"{JOBS}/{job}/log", b"")
                if isinstance(log, _ZeroFile):
                    page = log.page(first, JOB_LOG_PAGE)
                else:
                    page = log[first : first + JOB_LOG_PAGE]
                return _finished(0, b64encode(page))
            case ["logs", job, lines]:
                log = files.get(f"{JOBS}/{job}/log", b"")
                if isinstance(log, _ZeroFile):
                    log = log.page(max(0, len(log) - MIB), MIB)
                else:
                    log = log[-MIB:]  # Match the final tail -c in hostbox-job.
                kept = log.splitlines(True)
                first = max(0, len(kept) - int(lines))
                return _finished(0, b"".join(kept[first:]))
            case ["kill", job, name] if state(job).endswith(" running\n"):
                code = 128 + getattr(signal, f"SIG{name}")
                pid = memory.jobs[job]
                command = memory.running.pop(pid)
                ended = self._write(instance, f"{JOBS}/{job}/exit", b"%d\n" % code)
                if ended.status.exit_code:
                    # An older disk may have spent even the exit reservation.
                    # Keep the kill retryable after the caller frees space.
                    memory.running[pid] = command
                    return ended
        return _finished(0, state(words[1]).encode())

    def _file_write(
        self, instance: _Instance, spec: base.ExecSpec, op: str, path: str, args
    ) -> _Process:
        files = self._files_at(instance, path) or {}

        def wrote(data: bytes, at: str, *, append=False) -> _Process:
            done = self._write(instance, at, data, append=append)
            failed = done.status.exit_code
            return _finished(guest_files.CANNOT, stderr=done.stderr) if failed else done

        match op, args:
            case "begin", [folder, parents, temporary]:
                special = path.startswith("/dev/") or self._is_folder(instance, path)
                if special and path not in self._links(instance):
                    return _finished(guest_files.SPECIAL)
                if parents != "true" and not self._is_folder(instance, folder):
                    return _finished(guest_files.NO_PARENT)
                return wrote(b"", temporary)
            case "append", []:
                return wrote(spec.stdin, path, append=True)
            case "commit", [temporary, mode]:
                self._host.disks[instance.spec.machine_id].modes[path] = int(mode, 8)
                self._links(instance).pop(path, None)
                files[path] = files.pop(temporary)
            case "abort", []:
                files.pop(path, None)
        return _finished(0)

    async def list_foreign(self) -> list[base.ForeignInfo]:
        host = self._host
        tables = {
            "disk": host.disks, "instance": host.instances, "image": host.images,
            "snapshot": host.snapshots,
        }  # fmt: skip
        return [
            base.ForeignInfo(kind, name, item.install_id)
            for kind, table in tables.items()
            for name, item in table.items()
            if item.install_id != self.install_id
        ]
