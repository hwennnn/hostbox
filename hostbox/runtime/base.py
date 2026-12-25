"""Define the runtime contract and failures the engine can recover from."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter
from typing import Literal, Protocol

from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template

EXEC_TOKEN = "HOSTBOX_EXEC"
# Each user's HOME, which every exec gets over the image's, on every runtime.
HOMES = {"agent": "/data/home", "desktop": "/data/desktop", "init": "/"}
PROXY_SET = ("HTTPS_PROXY", "HTTP_PROXY", "https_proxy", "http_proxy")
BUNDLE = "/run/hostbox/certs.pem"
TRUST = ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE")
PROXY_NAMES = {*PROXY_SET, "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"}
# Kills the process group of each process that carries the token and of each pid
# given, and ends once none of them has a live process. A group is a pid over 1 that
# is not the script's own: 0 is the guest's first process's, and -1 would be all.
# A name may hold newlines and parentheses, so a stat's fields follow its last ") ".
KILL_BY_TOKEN = f"""pattern="{EXEC_TOKEN}=$0" groups=" "
group() {{
    case $1 in "" | 0* | *[!0-9]*) return ;; esac
    [ "$1" -gt 1 ] && [ "$1" != $$ ] && groups="${{groups/ $1 / }}$1 "
}} 2>/dev/null
fields() {{
    stat=; read -r -d "" stat < "$1"
    case $stat in *") "*) set -- ${{stat##*) }}; state=$1 pgid=$3 ;; *) return 1 ;; esac
}} 2>/dev/null
for pid in "$@"; do group "$pid"; done
while
    left=
    for file in $(grep -lsxzF "$pattern" /proc/[0-9]*/environ); do
        pid=${{file%/*}}; pid=${{pid##*/}}; left="$left $pid"
        fields "${{file%/*}}/stat" && group "$pgid"
    done 2>/dev/null
    for file in /proc/[0-9]*/stat; do
        fields "$file" || continue
        pid=${{file%/*}}
        case $state:$groups in [ZX]:*) ;; *" $pgid "*) left="$left ${{pid##*/}}" ;; esac
    done 2>/dev/null
    [ -n "$left" ]
do
    for pid in $groups; do kill -9 -- "-$pid"; done 2>/dev/null
    kill -9 $left 2>/dev/null
done
exit 0"""
# The agent's input as hostboxd starts it in a desktop, and the check that ends
# every such process of desktop's, releases the keys and buttons a killed one
# held down, and says 0 only then.
# The browser's broker answers `idle` once its request in flight has ended: a click
# whose asker was killed sends no mouse event after that.
BROKER = "/usr/local/lib/hostbox/browser.py"
INPUT = (f"^(xdotool (mousemove|click|type|key) |"
         f"python3 -I {BROKER} ask (click|type|press|navigate|tab)( |$))")
END_INPUT = f"""pkill -KILL -U desktop -f "$0"
for _ in $(seq 50); do
    pgrep -U desktop -f "$0" >/dev/null; found=$?
    [ "$found" = 1 ] && break; [ "$found" = 0 ] || exit 2; sleep 0.1
done
[ "$found" = 1 ] || exit 1
[ ! -e {BROKER} ] || python3 -I {BROKER} ask idle || exit 4
xdotool keyup --delay 0 $(seq 10 255) || exit 3
for button in 1 2 3; do xdotool mouseup "$button" || exit 3; done"""


# A guest's processes go before the host's when the host runs out of memory.
# isolation.md says why 500 and not 1000.
GUEST_OOM_SCORE_ADJ = 500
SHELL = ["/bin/bash", "--noprofile", "--norc", "-p", "-c"]
# A graceful stop ends a template's screen through its own script first, which
# lets the browser quit and write its profile (desktop.md); `exec` leaves no
# shell of desktop's for the script's own signals to end.
STOP_SCREEN = "D=/usr/local/bin/hostbox-desktop; [ ! -x $D ] || exec $D stop"
SCREEN_SECONDS = 70
GRACE = (
    ("desktop", STOP_SCREEN, SCREEN_SECONDS),
    ("agent", "kill -TERM -1", 1),
    ("desktop", "kill -TERM -1", 1),
)


def kill_by_token(token: str, *leaders: str) -> list[str]:
    pids = [pid for pid in leaders if pid.isascii() and pid.isdigit()]
    return [*SHELL, KILL_BY_TOKEN, token, *pids]


class Steps:
    """Where one runtime call spent its time: a step lasts until the next begins. The
    first named holds the time before it, and `first` names a call that names none."""

    def __init__(self, first: str) -> None:
        self.current, self.named, self.failed = first, False, None
        self.began, self.taken = perf_counter(), {}

    def begin(self, name: str) -> None:
        if self.named:
            self.end()
        self.current, self.named = name, True

    def end(self) -> None:
        now = perf_counter()
        self.taken[self.current] = self.taken.get(self.current, 0.0) + now - self.began
        self.began = now

    def said(self) -> list[dict[str, object]]:
        failed = {self.failed: {"failed": True}}
        return [{"step": n, "ms": round(s * 1000, 3)} | failed.get(n, {})
                for n, s in self.taken.items()]  # fmt: skip


STEPS: ContextVar[Steps | None] = ContextVar("steps", default=None)


def step(name: str) -> None:
    """Begins a step of the runtime call that `timed` wraps, if one does."""
    if steps := STEPS.get():
        steps.begin(name)


@contextmanager
def timed(first: str) -> Iterator[Steps]:
    """Times the runtime call inside. The step it was in when it raised failed."""
    steps = Steps(first)
    token = STEPS.set(steps)
    try:
        yield steps
    except Exception:
        steps.failed = steps.current
        raise
    finally:
        STEPS.reset(token)
        steps.end()


@dataclass(eq=False)
class Unsupported(Exception):
    capability: str


@dataclass(eq=False)
class DiskBusy(Exception):
    machine_id: str


@dataclass(eq=False)
class DiskMissing(Exception):
    machine_id: str
    reason: str = ""


@dataclass(eq=False)
class ImageMissing(Exception):
    machine_id: str
    reason: str = ""


@dataclass(eq=False)
class RuntimeUnavailable(Exception):
    reason: str
    context: str = ""
    status: int = 0  # the HTTP status the engine answered with, 0 where none

    def __str__(self):
        return self.context + self.reason


@dataclass(eq=False)
class ListedInPart(RuntimeUnavailable):
    """A listing the engine marked incomplete. ensure_disk lists before it makes
    anything, so from there it means nothing was made in that call.
    `said` is the engine's own words, which can name the host's paths and another
    install's volumes: hostboxd's log carries them, and no answer does."""

    said: str = ""

    def __str__(self):
        return f"{self.context}{self.reason}: {self.said}"


class HostRefused(RuntimeUnavailable):
    """The host refused a step, as a missing permission does: waiting mends nothing."""


@dataclass(eq=False)
class MoveFailed(RuntimeUnavailable):
    """A snapshot's move into the pool failed. `code` is a class of why that names
    no path or volume: no_room, not_own_volume, copy_failed, or other."""

    code: str = "other"


class NotSent(RuntimeUnavailable):
    """A call that failed before any of it was sent, so from exec nothing ran."""


@contextmanager
def unsent() -> Iterator[None]:
    try:
        yield
    except NotSent:
        raise
    except RuntimeUnavailable as error:
        raise NotSent(error.reason, error.context) from error


@dataclass(frozen=True)
class NoNetwork:
    pass


@dataclass(frozen=True)
class ProxyOnly:
    hosts: tuple[str, ...]
    secrets: tuple[str, ...] = ()


type NetworkSpec = NoNetwork | ProxyOnly
type SnapshotRef = str


@dataclass(frozen=True)
class InstanceSpec:
    instance_id: str
    machine_id: str
    install_id: str
    run: str
    template_digest: str
    vcpus: int
    mem_mib: int
    network: NetworkSpec
    env: dict[str, str]
    restore: bool
    template_id: str = "base"


@dataclass(frozen=True)
class InstanceStatus:
    instance_id: str
    machine_id: str
    phase: Literal["starting", "ready", "exited"]
    exit_reason: Literal["oom", "killed", "exited"] | None
    started_at: datetime


@dataclass(frozen=True)
class DiskInfo:
    machine_id: str
    size_bytes: int
    complete: bool = True


@dataclass(frozen=True)
class SnapshotInfo:
    snapshot_id: str
    size_bytes: int
    complete: bool = True


@dataclass(frozen=True)
class ImageInfo:
    machine_id: str
    run: str
    size_bytes: int


@dataclass(frozen=True)
class ForeignInfo:
    kind: Literal["disk", "snapshot", "instance", "image", "network"]
    name: str
    install_id: str


@dataclass(frozen=True)
class ExecSpec:
    argv: list[str]
    cwd: str
    env: dict[str, str]
    stdin: bytes | None
    user: Literal["agent", "desktop", "init"]
    timeout_seconds: int


@dataclass(frozen=True)
class ExitStatus:
    exit_code: int
    signal: int | None
    timed_out: bool
    oom_killed: bool
    truncated: bool = False


@dataclass(frozen=True)
class Stats:
    cpu_seconds: float
    mem_bytes: int
    mem_limit_bytes: int
    pids: int
    disk_used_bytes: int | None


@dataclass(frozen=True)
class TcpPort:
    port: int


@dataclass(frozen=True)
class UnixSocket:
    path: str
    user: Literal["agent", "desktop", "init"]


VNC = UnixSocket("/run/hostbox-desktop/vnc.sock", "desktop")
type StreamTarget = TcpPort | UnixSocket
type ByteStream = tuple[asyncio.StreamReader, asyncio.StreamWriter]


class ExecHandle(Protocol):
    def output(self) -> AsyncIterator[tuple[Literal["stdout", "stderr"], bytes]]: ...
    async def wait(self) -> ExitStatus: ...
    async def kill(self) -> None: ...


class Runtime(Protocol):
    kind: str
    templates_in_data: bool

    def capabilities(self) -> Capabilities: ...

    async def list_templates(self) -> list[Template]: ...
    async def remove_template(self, template_id: str, digest: str) -> int: ...

    async def ensure_disk(
        self, machine_id: str, size_gib: int, source: SnapshotRef | None
    ) -> None: ...
    async def remove_disk(self, machine_id: str) -> None: ...
    async def list_disks(self) -> list[DiskInfo]: ...
    async def measure_disks(self) -> dict[str, int]: ...

    async def save_snapshot(self, machine_id: str, snapshot_id: str) -> int: ...
    async def remove_snapshot(self, snapshot_id: str) -> None: ...
    async def list_snapshots(self) -> list[SnapshotInfo]: ...

    async def ensure_instance(self, spec: InstanceSpec) -> InstanceStatus: ...
    async def destroy_instance(
        self, instance_id: str, grace_seconds: int = 0
    ) -> None: ...
    async def list_instances(self) -> list[InstanceStatus]: ...
    async def update_egress(self, instance_id: str, network: NetworkSpec) -> None: ...

    async def suspend_instance(self, instance_id: str) -> None: ...
    async def remove_image(self, machine_id: str) -> None: ...
    async def list_images(self) -> list[ImageInfo]: ...

    async def exec(self, instance_id: str, spec: ExecSpec) -> ExecHandle: ...
    async def open_stream(
        self, instance_id: str, target: StreamTarget
    ) -> ByteStream: ...
    async def stats(self, instance_id: str) -> Stats: ...
    async def set_clocks(self) -> None: ...
    async def egress_counts(self) -> dict[tuple[str, str], int]: ...
    async def egress_log(self, machine_id: str) -> dict | None: ...
    async def mend_route(self) -> None: ...

    async def list_foreign(self) -> list[ForeignInfo]: ...
