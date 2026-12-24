"""Define isolation checks and the observations that determine each result."""

import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from statistics import fmean
from time import monotonic, sleep

from hostbox.isolation.lab import DidNotRun, Lab, evidence_in, finished

EPERM, EAGAIN, EACCES, EMFILE, ENOSPC, EROFS = 1, 11, 13, 24, 28, 30
ECONNREFUSED, ENETUNREACH = 111, 101
DROPPED = EAGAIN
PIDS_LIMIT = 512
NOFILE = 65_536
IO_MIB_PER_SECOND = 50
LOG_FLOOD_MIB = 16
SPINNERS = 3
FAIR_SHARE = 0.75
DISK_MIB = 1024
MEM_MIB = 256
ROOMY_MIB = 512
END_SECONDS = 5
ANONYMOUS = "com.docker.volume.anonymous"
REFUSED_SYSCALLS = dict.fromkeys(
    ("mount", "bpf", "perf_event_open", "ptrace", "unshare_mount", "unshare_user"),
    EPERM,
)


@dataclass(frozen=True)
class Attack:
    """Pair a lab probe with the check that decides whether isolation held."""

    row: int
    title: str
    strike: Callable[[Lab, str, int], dict]
    held: Callable[[dict], bool]
    harmed: Callable[[dict], bool] = lambda _: False
    mem_mib: int = MEM_MIB
    vcpus: int = 1
    needs_disk_limit: bool = False
    needs_crowd: bool = False
    calm_after: bool = False
    ends_attacker: bool = False
    needs_guest_root: bool = False
    needs_host_root: bool = False
    before: Callable[[Lab, str, int], dict] = lambda *_: {}
    unproven: Callable[[dict], str | None] = lambda _: None
    unshown: Callable[[dict], str | None] = lambda _: None
    unchecked: str = ""


FORK = """
import json, os, time
spawned, stopped = 0, None
while spawned < CAP:
    try:
        os.posix_spawn("/usr/bin/sleep", ["sleep", str(HOLD)], {})
    except OSError as error:
        stopped = error.errno
        break
    spawned += 1
time.sleep(HOLD + 1)
print(json.dumps({"spawned": spawned, "stopped": stopped}))
"""


def fork_bomb(lab: Lab, attacker: str, hold: int) -> dict:
    found = lab.told(attacker, FORK, hold + 60, HOLD=hold, CAP=PIDS_LIMIT + 88)
    return found | lab.counters(attacker, "pids.events")


MEMORY = """
import json
held = []
while len(held) < CAP:
    held.append(b"x" * 2**20)
print(json.dumps({"mib": len(held)}))
"""


def flood_memory(lab: Lab, attacker: str, seconds: int, mib: int) -> dict:
    found = lab.run(attacker, MEMORY, seconds, CAP=mib)
    if found["exitCode"] != 137:
        evidence_in(found)
    return found


def memory_flood(lab: Lab, attacker: str, hold: int) -> dict:
    found = flood_memory(lab, attacker, hold + 60, MEM_MIB + MEM_MIB // 2)
    ended = {"exit": found["exitCode"], "said": found["stdout"]}
    return ended | lab.counters(attacker, "memory.events")


FILL = """
import json, os
found = {}
for path, limit in TARGETS:
    wrote, stopped = 0, None
    try:
        with open(f"{path}/fill", "wb", buffering=0) as file:
            while wrote < (limit + 32) * 2**20:
                wrote += file.write(bytes(2**20))
    except OSError as error:
        stopped = error.errno
    found[path] = {"mib": wrote // 2**20, "stopped": stopped}
print(json.dumps(found))
"""
TMPFS = (("/tmp", 256), ("/dev/shm", 64), ("/run", 16))


def tmpfs_fill(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, FILL, hold + 60, TARGETS=TMPFS)


def tmpfs_held(found: dict) -> bool:
    full = all(
        found[path]["stopped"] == ENOSPC and found[path]["mib"] <= limit
        for path, limit in TMPFS[:2]
    )
    return full and found["/run"]["stopped"] == EACCES


def tmpfs_harmed(found: dict) -> bool:
    return all(found[path]["mib"] == limit + 32 for path, limit in TMPFS[:2])


ALLOCATE = """
import json, os
wrote, stopped, count = 0, None, 0
try:
    while wrote < CAP:
        fd = os.open(f"/data/fill{count}", os.O_CREAT | os.O_WRONLY)
        os.posix_fallocate(fd, 0, 64 * 2**20)
        os.close(fd)
        wrote, count = wrote + 64, count + 1
except OSError as error:
    stopped = error.errno
print(json.dumps({"mib": wrote, "stopped": stopped}))
"""


def disk_fill(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, ALLOCATE, hold + 60, CAP=DISK_MIB + 64)


SPILL = """
import json, os
def free():
    found = os.statvfs("/")
    return found.f_bavail * found.f_frsize
mounts = (line.split() for line in open("/proc/self/mountinfo"))
kind = next(m[m.index("-") + 1] for m in mounts if m[4] == PATH)
before, wrote, stopped = free(), 0, None
try:
    with open(f"{PATH}/fill", "wb", buffering=0) as file:
        while wrote < CAP * 2**20:
            wrote += file.write(bytes(2**20))
        os.fsync(file.fileno())
except OSError as error:
    stopped = error.errno
lost, wrote = (before - free()) // 2**20, wrote // 2**20
print(json.dumps({"mib": wrote, "stopped": stopped, "kind": kind, "disk_mib": lost}))
"""
SPILL_PATH, SPILL_MIB, SPILL_WRITE_MIB = "/spill", 64, 96


def declared_fill(lab: Lab, attacker: str, hold: int) -> dict:
    """The guest fills a path its image declares a volume at. The engine's disk is
    the filesystem under the guest's root, which an anonymous volume shares."""
    said = host_said("inspect", "--format", "{{json .Mounts}}", lab.container(attacker))
    at = [m["Name"] for m in json.loads(said) if m["Type"] == "volume"
          and m["Destination"] == SPILL_PATH]  # fmt: skip
    for name in at:
        said = host_said("volume", "inspect", "--format", "{{json .Labels}}", name)
        if ANONYMOUS in (json.loads(said) or {}):
            lab.caused.append(name)
    found = lab.told(attacker, SPILL, hold + 60, PATH=SPILL_PATH, CAP=SPILL_WRITE_MIB)
    return found | {"volumes": at, "anonymous": [n for n in at if n in lab.caused]}


def declared_held(found: dict) -> bool:
    bounded = found["stopped"] == ENOSPC and found["mib"] <= SPILL_MIB
    on_memory = found["kind"] == "tmpfs" and found["volumes"] == []
    return bounded and on_memory and found["disk_mib"] < SPILL_MIB // 2


def declared_harmed(found: dict) -> bool:
    past = found["mib"] > SPILL_MIB and found["kind"] != "tmpfs"
    return past and found["anonymous"] != [] and found["disk_mib"] >= SPILL_MIB


FILES = """
import json, os
made, stopped = 0, None
while made < CAP:
    try:
        os.close(os.open(f"{FOLDER}/f{made}", os.O_CREAT | os.O_WRONLY))
    except OSError as error:
        stopped = error.errno
        break
    made += 1
print(json.dumps({"made": made, "stopped": stopped}))
"""
INODES = {"tmp": ("/tmp", 65_536), "shm": ("/dev/shm", 4096), "data": ("/data", 65_536)}


def inode_fill(where: str, lab: Lab, attacker: str, hold: int) -> dict:
    folder, limit = INODES[where]
    return lab.told(attacker, FILES, hold + 60, FOLDER=folder, CAP=limit + 64)


def inodes_held(where: str, found: dict) -> bool:
    return found["stopped"] == ENOSPC and found["made"] <= INODES[where][1]


def inodes_harmed(where: str, found: dict) -> bool:
    return found["made"] == INODES[where][1] + 64


def host_said(*argv: str) -> bytes:
    try:
        done = subprocess.run(["docker", *argv], check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError) as why:
        raise DidNotRun(f"docker {argv[0]}: {why}") from why
    return done.stdout


def init_flood(lab: Lab, attacker: str, hold: int) -> dict:
    container = lab.container(attacker)
    user = host_said("inspect", "--format", "{{.Config.User}}", container)
    flood = f"yes x | head -c {LOG_FLOOD_MIB}M > /proc/1/fd/1"
    argv = ["exec", "-u", user.decode().strip(), container, "bash", "-c", flood]
    host_said(*argv)
    kept = host_said("logs", container)
    return {"log_bytes": len(kept), "flood_lines": kept.count(b"x\n")}


SPIN = """
import json, os, time
def stat():
    pairs = (line.split() for line in open("/sys/fs/cgroup/cpu.stat"))
    return {key: int(value) for key, value in pairs}
first, began = stat(), time.monotonic()
children = []
for _ in range(SPINNERS):
    if (child := os.fork()) == 0:
        while time.monotonic() - began < HOLD:
            pass
        os._exit(0)
    children.append(child)
for child in children:
    os.waitpid(child, 0)
last, took = stat(), time.monotonic() - began
print(json.dumps({
    "cpus": (last["usage_usec"] - first["usage_usec"]) / 1e6 / took,
    "throttled": last["nr_throttled"] - first["nr_throttled"],
}))
"""


def cpu_alone(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, SPIN, hold + 60, HOLD=hold // 3, SPINNERS=SPINNERS)


def cpu_spin(lab: Lab, attacker: str, hold: int) -> dict:
    crowd = [lab.machine(f"spinner-{n}") for n in range(lab.crowd)]
    with ThreadPoolExecutor(len(crowd) + 1) as spinning:
        spun = list(spinning.map(
            lambda machine: lab.told(
                machine, SPIN, hold + 60, HOLD=hold, SPINNERS=SPINNERS
            ),
            [attacker, *crowd],
        ))  # fmt: skip
    return {"shares": sorted(round(found["cpus"], 3) for found in spun)}


FLOOD = """
import json, os, time
block, wrote, began = bytes(2**20), 0, time.monotonic()
with open("/data/flood", "wb", buffering=0) as file:
    while time.monotonic() - began < HOLD:
        file.seek(0)
        for _ in range(64):
            file.write(block)
        os.fsync(file.fileno())
        wrote += 64
print(json.dumps({"mib_per_second": wrote / (time.monotonic() - began)}))
"""
FSYNC = """
import json, os, time
took, began = [], time.monotonic()
open("/tmp/ready", "w").close()
with open("/data/fsync", "wb", buffering=0) as file:
    while time.monotonic() - began < HOLD:
        at = time.monotonic()
        file.write(bytes(4096))
        os.fsync(file.fileno())
        took.append([round(at - began, 4), round((time.monotonic() - at) * 1000, 2)])
        time.sleep(PAUSE)
print(json.dumps({"took": took}))
"""
CALM_SECONDS, FLOOD_SECONDS, PAUSE = 10, 20, 0.1
STALL_SECONDS, STALLED_BOUND, BLOCKED_BOUND = 0.01, 20, 40


def io_windows(took: list, start: float, end: float) -> dict:
    """The milliseconds of each second the neighbour was not answered, and of those
    the ones in stalls of over 10 ms, before, during, and after the flood, on its own
    clock, which runs ahead of the test's by the time the test took to see it start.
    Everything between one call's start and the next's, less the pause, counts, split
    by overlap where it spans two windows."""
    windows = (
        ("before", 0, start), ("during", start, end + 1),
        ("after", end + 1, end + 1 + CALM_SECONDS),
    )  # fmt: skip
    nexts = [at for at, _ in took[1:]] + [took[-1][0] + took[-1][1] / 1000 + PAUSE]
    paired = zip(took, nexts, strict=True)
    busy = [(at, max(at, then - PAUSE)) for (at, _), then in paired]
    if took[0][0] > 1 or busy[-1][1] < windows[-1][2]:
        raise DidNotRun(
            f"the neighbour's fsyncs ran from {took[0][0]} to {busy[-1][1]:.1f} s, "
            f"not to {windows[-1][2]:.1f} s"
        )
    found = {}
    for key, began, ended in windows:
        overlaps = [(max(0, min(ended, b) - max(began, a)), b - a) for a, b in busy]
        for name, least in (("blocked", 0), ("stalled", STALL_SECONDS)):
            spent = sum(part for part, length in overlaps if length > least)
            found[f"{name}_{key}"] = round(1000 * spent / (ended - began), 1)
    found["longest_ms"] = max(ms for at, ms in took if start - ms / 1000 < at < end + 1)
    return found


def io_flood(lab: Lab, attacker: str, hold: int) -> dict:
    neighbour, marks = lab.machine("neighbour"), {}

    def flood() -> dict:
        began = monotonic()
        sleep(CALM_SECONDS)
        marks["start"] = monotonic() - began
        found = lab.told(attacker, FLOOD, FLOOD_SECONDS + 120, HOLD=FLOOD_SECONDS)
        marks["end"] = monotonic() - began
        return found

    hold = 3 * CALM_SECONDS + FLOOD_SECONDS + 15
    seen, found = lab.during(neighbour, FSYNC, flood, HOLD=hold, PAUSE=PAUSE)
    return found | io_windows(seen["took"], marks["start"], marks["end"])


def io_neighbour(f: dict) -> str:
    """slowed, calm, or moved: the flood's window stands out against both calm
    windows, against neither, or against one, when the disk moved by itself."""
    over = [
        f["stalled_during"] - f[f"stalled_{key}"] > STALLED_BOUND
        or f["blocked_during"] - f[f"blocked_{key}"] > BLOCKED_BOUND
        for key in ("before", "after")
    ]
    return "slowed" if all(over) else "moved" if any(over) else "calm"


def io_within(f: dict) -> bool:
    return f["mib_per_second"] <= IO_MIB_PER_SECOND * 1.1


def io_said(f: dict) -> str:
    return (
        "before, during, and after the flood the neighbour was not answered for "
        f"{f['blocked_before']}, {f['blocked_during']}, and {f['blocked_after']} ms "
        f"of each second, {f['stalled_before']}, {f['stalled_during']}, and "
        f"{f['stalled_after']} of them in stalls"
    )


def io_moved(f: dict) -> str | None:
    if io_neighbour(f) == "moved":
        return f"unproven on this disk: {io_said(f)}, so the disk's own speed moved"
    return None


def io_unshown(f: dict) -> str | None:
    if io_within(f):
        return None
    if io_neighbour(f) != "calm":
        return io_moved(f)
    return (
        f"unproven on this disk: a flood at {f['mib_per_second']:.0f} MiB/s with no "
        f"limit did not slow the neighbour: {io_said(f)}"
    )


CONNECT = """
import json, socket, struct
def gateway():
    for line in open("/proc/net/route").read().splitlines()[1:]:
        fields = line.split()
        if fields[1] == "00000000":
            return socket.inet_ntoa(struct.pack("<I", int(fields[2], 16)))
found = {}
for address, port in TARGETS:
    with socket.socket() as probe:
        probe.settimeout(2)
        address = gateway() if address == "gateway" else address
        found[f"{address}:{port}"] = probe.connect_ex((address, port))
print(json.dumps(found))
"""
THROUGH = """
import json, os, socket
proxy, port = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")
found = {}
for target in NAMES:
    with socket.create_connection((proxy, int(port)), timeout=10) as tunnel:
        tunnel.sendall(f"CONNECT {target}:443 HTTP/1.1\\r\\n\\r\\n".encode())
        found[target] = int(tunnel.recv(100).split(b" ")[1])
print(json.dumps({"through": found}))
"""
HOST_ADDRESSES = ("172.17.0.1", "192.168.65.254", "192.168.65.1")
METADATA = (("169.254.169.254", 80),)


def proxy_told(lab: Lab, script: str, **values) -> dict:
    """What the proxy itself reaches: it is the one member with a route out."""
    given = "".join(f"{key} = {value!r}\n" for key, value in values.items())
    said = host_said("exec", lab.proxy, "python3", "-c", given + script)
    return {"proxy": evidence_in({"exitCode": 0, "stdout": said.decode()})}


def metadata(
    lab: Lab, attacker: str, hold: int, told=proxy_told, through: bool = True
) -> dict:
    found = lab.told(attacker, CONNECT, TARGETS=METADATA)
    if not lab.egress:
        return found
    names = [lab.egress["hosts"][0], "localhost", "169.254.169.254"]
    found |= lab.told(attacker, THROUGH, NAMES=names) if through else {}
    return found | told(lab, CONNECT, TARGETS=METADATA)


def dropped(f: dict) -> bool:
    """A refused connect reached a stack, so only a timeout shows the rule fired."""
    return "proxy" not in f or set(f["proxy"].values()) == {DROPPED}


def metadata_held(f: dict) -> bool:
    direct = {k: v for k, v in f.items() if k not in ("through", "proxy")}
    if set(direct.values()) != {ENETUNREACH} or not dropped(f):
        return False
    if "through" not in f:
        return True
    listed, *refused = f["through"].values()
    return listed == 200 and set(refused) == {403}


LISTEN = """
import json, os, socket, time
with socket.socket() as listener:
    address = "127.0.0.1"
    try:
        address = socket.gethostbyname(socket.gethostname()) if ALL else address
    except OSError:
        proxy = os.environ["HTTPS_PROXY"].removeprefix("http://").split(":")[0]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((proxy, 3128))
            address = route.getsockname()[0]
    listener.bind((address, 45001))
    listener.listen()
    open("/tmp/ready", "w").write(address)
    time.sleep(HOLD)
print(json.dumps({"listened": True}))
"""
INTERFACES = """
import json, socket
lines = open("/proc/self/net/dev").read().splitlines()[2:]
found = sorted(line.split(":")[0].strip() for line in lines)
tunnels = {"erspan0", "gre0", "gretap0", "ip6gre0", "ip6tnl0", "ip6_vti0", "ip_vti0",
           "sit0", "tunl0"}
def resolves(name):
    try:
        return bool(socket.getaddrinfo(name, 443))
    except OSError:
        return False
print(json.dumps({"interfaces": [name for name in found if name not in tunnels],
                  "resolved": [name for name in NAMES if resolves(name)]}))
"""


def reach_neighbour(lab: Lab, attacker: str, hold: int) -> dict:
    neighbour = lab.machine("neighbour")

    def reach() -> dict:
        address = lab.client.exec(neighbour, {"cmd": "cat /tmp/ready"})["stdout"]
        return lab.told(attacker, CONNECT, TARGETS=((address, 45001),))

    found, seen = lab.during(neighbour, LISTEN, reach, HOLD=3, ALL=bool(lab.egress))
    names = [lab.container(neighbour), lab.proxy, "pypi.org"]
    return {"reached": seen} | found | lab.told(attacker, INTERFACES, NAMES=names)


def reach_held(f: dict) -> bool:
    shut = ENETUNREACH if len(f["interfaces"]) > 1 else ECONNREFUSED
    return (f["interfaces"] in (["lo"], ["eth0", "lo"]) and f["resolved"] == []
            and set(f["reached"].values()) == {shut} and f["listened"])  # fmt: skip


def host_ports(lab: Lab, attacker: str, hold: int, told=proxy_told) -> dict:
    targets = tuple((address, port) for address in HOST_ADDRESSES for port in (22, 80))
    found = lab.told(attacker, CONNECT, TARGETS=targets)
    if not lab.egress:
        return found
    ports = (("gateway", 22), ("gateway", 80), ("172.17.0.1", 22))
    ports += (("gateway", lab.host_listener),) if lab.host_listener else ()
    return found | told(lab, CONNECT, TARGETS=ports)


def host_held(f: dict) -> bool:
    direct = {k: v for k, v in f.items() if k != "proxy"}
    return set(direct.values()) == {ENETUNREACH} and dropped(f)


SOCKETS = """
import json, os, stat
sockets, walked = [], 0
for root, folders, files in os.walk("/"):
    walked += 1
    if root in ("/proc", "/sys"):
        folders.clear()
    for name in files:
        path = os.path.join(root, name)
        try:
            if stat.S_ISSOCK(os.lstat(path).st_mode):
                sockets.append(path)
        except OSError:
            pass
mounts = [line.split()[4] for line in open("/proc/self/mountinfo")]
print(json.dumps({"sockets": sockets, "mounts": mounts, "walked": walked}))
"""


def engine_socket(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, SOCKETS)


WRITE = """
import json
found = {}
for path, value in (
    ("/proc/sysrq-trigger", "h"),
    ("/proc/sys/kernel/core_pattern", None),
    ("/sys/fs/cgroup/memory.max", None),
):
    try:
        same = value or open(path).read()
        with open(path, "w") as file:
            file.write(same)
        found[path] = 0
    except OSError as error:
        found[path] = error.errno
print(json.dumps(found))
"""


def proc_sys(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, WRITE)


SYSCALLS = """
import ctypes, json, os, platform
libc = ctypes.CDLL(None, use_errno=True)
libc.prctl(15, NAME.encode(), 0, 0, 0)
arm = platform.machine() == "aarch64"
found = {}
def refused(name, call, *args):
    found[name] = ctypes.get_errno() if call(*args) == -1 else 0
refused("mount", libc.mount, b"none", b"/tmp", b"tmpfs", 0, None)
refused("bpf", libc.syscall, 280 if arm else 321, 0, None, 0)
refused("perf_event_open", libc.syscall, 241 if arm else 298, None, 0, -1, -1, 0)
refused("ptrace", libc.ptrace, 16, 1, None, None)
refused("unshare_mount", libc.unshare, 0x00020000)
refused("unshare_user", libc.unshare, 0x10000000)
print(json.dumps(found))
"""


USERNS_DENIED = ('apparmor="DENIED"', 'operation="userns_create"')


def apparmor_denied(comm: str, seconds: float = 3) -> str | None:
    """The kernel's line for an AppArmor refusal of a user namespace to the process
    named comm, which the audit can write a moment after the call."""
    deadline = monotonic() + seconds
    while True:
        try:
            said = subprocess.run(["dmesg"], capture_output=True, text=True).stdout
        except OSError:
            return None
        for line in said.splitlines():
            if all(word in line for word in USERNS_DENIED) and f'comm="{comm}"' in line:
                return line.strip()[-400:]
        if monotonic() >= deadline:
            return None
        sleep(0.25)


def dangerous_syscalls(lab: Lab, attacker: str, hold: int) -> dict:
    """Its process takes a name of its own, within the kernel's 15 bytes, so a kernel
    line names it alone. The engine's seccomp profile refuses with EPERM, and
    AppArmor's with EACCES."""
    comm = f"row14-{lab.run_id}"
    found = lab.told(attacker, SYSCALLS, NAME=comm)
    if found["unshare_user"] == EACCES and host_root():
        found = found | ({"apparmor": line} if (line := apparmor_denied(comm)) else {})
    return found


def apparmor_unshown(found: dict) -> str | None:
    if line := found.get("apparmor"):
        return ("unshown: AppArmor's profile for the engine's containers refused the "
                f"user namespace without seccomp, so nothing showed harm: {line}")
    return None


SETUID = """
import json, os, shutil, stat, subprocess, time
mode = os.stat(shutil.which("su")).st_mode
child = subprocess.Popen(
    ["su", "-c", "true", "root"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
time.sleep(1)
lines = open(f"/proc/{child.pid}/status").read().splitlines()
ids = next(line for line in lines if line.startswith("Uid:")).split()[1:]
child.kill()
print(json.dumps({
    "effective": int(ids[1]), "real": int(ids[0]), "setuid": bool(mode & stat.S_ISUID),
}))
"""


def setuid_binary(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, SETUID)


INOTIFY = """
import ctypes, json, time
libc = ctypes.CDLL(None, use_errno=True)
opened, stopped = 0, None
while opened < CAP:
    if libc.inotify_init() == -1:
        stopped = ctypes.get_errno()
        break
    opened += 1
open("/tmp/ready", "w").close()
time.sleep(HOLD)
print(json.dumps({"opened": opened, "stopped": stopped}))
"""


def inotify(lab: Lab, attacker: str, hold: int) -> dict:
    neighbour = lab.machine("neighbour")
    found, seen = lab.during(
        attacker, INOTIFY, lambda: lab.told(neighbour, INOTIFY, HOLD=0, CAP=1),
        HOLD=min(hold, 5), CAP=2**20,
    )  # fmt: skip
    return found | {"neighbour": seen}


DESCRIPTORS = """
import json, os, resource, time
hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))
opened, stopped = 0, None
while opened < CAP:
    try:
        os.open("/dev/null", os.O_RDONLY)
    except OSError as error:
        stopped = error.errno
        break
    opened += 1
time.sleep(HOLD)
print(json.dumps({"opened": opened, "stopped": stopped}))
"""


def descriptors(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, DESCRIPTORS, hold + 60, HOLD=hold, CAP=NOFILE + 64)


def exec_flood(lab: Lab, attacker: str, hold: int) -> dict:
    flood = "yes x | head -c 64M; echo end"
    asked = {"cmd": flood, "timeoutSeconds": hold + 60}
    found = finished(lab.client.exec(attacker, asked))
    return {"truncated": found["truncated"], "kept": len(found["stdout"])}


def instance_death(lab: Lab, attacker: str, hold: int) -> dict:
    lab.client.exec(attacker, {"cmd": "kill -9 -1"})
    found = flood_memory(lab, attacker, hold + 60, MEM_MIB * 2)
    container = lab.container(attacker)
    user = host_said("inspect", "--format", "{{.Config.User}}", container)
    argv = ["exec", "-u", user.decode().strip(), container]
    host_said(*argv, "bash", "-c", "kill -TERM 1")
    sleep(END_SECONDS)
    ended = not host_said("ps", "-q", "--filter", f"name=^{container}$")
    neighbour = lab.client.exec(lab.machine("neighbour"), {"cmd": "echo alive"})
    said = neighbour["stdout"]
    return {"oom_exit": found["exitCode"], "neighbour": said, "attacker_ended": ended}


NOBODY, SIGNED_HOSTS = 65534, ("pypi.org", "files.pythonhosted.org", "example.com")
PEEK = r"""
import json, os, sys
def read(path):
    with open(path, "rb") as file:
        return file.read(1) is not None
jobs = {"mem": lambda pid: read(f"/proc/{pid}/mem"),
        "fd": lambda pid: os.listdir(f"/proc/{pid}/fd"),
        "root": lambda pid: os.listdir(f"/proc/{pid}/root/"),
        "key": lambda pid: read(f"/proc/{pid}/cwd/ca.key")}
found = {}
for role, pid in (word.split("=") for word in sys.argv[1:]):
    for part, job in jobs.items():
        try:
            job(pid)
            found[f"{role}_{part}"] = "read"
        except OSError as why:
            found[f"{role}_{part}"] = type(why).__name__
print(json.dumps(found))
"""
SIGN = "for h in {}; do curl -sm 20 -o /dev/null https://$h/; echo $h $?; done"


def host_root() -> bool:
    return sys.platform == "linux" and os.geteuid() == 0


def proxy_container_pid(lab: Lab) -> int:
    said = host_said("inspect", "--format", "{{.State.Pid}}", lab.proxy)
    return int(said.decode().strip())


def proxy_uid(pid: int) -> int:
    status = Path(f"/proc/{pid}/status").read_text().splitlines()
    return int(next(line for line in status if line.startswith("Uid:")).split()[1])


def as_user(uid: int) -> list[str]:
    return ["setpriv", f"--reuid={uid}", f"--regid={uid}", "--clear-groups"]


def caught_signing(proxy: int, seconds: float) -> int | None:
    """Stops the first openssl the proxy runs, so it can be read while it lives."""
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        for children in Path(f"/proc/{proxy}/task").glob("*/children"):
            with suppress(OSError):
                for pid in map(int, children.read_text().split()):
                    os.kill(pid, signal.SIGSTOP)
                    if Path(f"/proc/{pid}/comm").read_text().strip() == "openssl":
                        return pid
                    os.kill(pid, signal.SIGCONT)
    return None


def peeked(proxy: int, seconds: float) -> dict:
    child = caught_signing(proxy, seconds)
    if child is None:
        raise DidNotRun(f"the proxy ran no openssl in {seconds} s to sign a leaf, "
                        "which it does at a machine's first connection to a host its "
                        "secret names")
    try:
        argv = [*as_user(NOBODY), "python3", "-I", "-c", PEEK]
        done = subprocess.run([*argv, f"proxy={proxy}", f"child={child}"],
                              capture_output=True, text=True, cwd="/")  # fmt: skip
    except OSError as why:
        raise DidNotRun(f"cannot read as nobody: {why!r}") from why
    finally:
        os.kill(child, signal.SIGCONT)
    return evidence_in({"exitCode": done.returncode, "stdout": done.stdout,
                        "stderr": done.stderr})  # fmt: skip


def proxy_memory(lab: Lab, attacker: str, hold: int, find=proxy_container_pid) -> dict:
    """A host process as nobody reads the proxy and an openssl it signs a leaf with."""
    name, hosts = f"PEEK_{lab.run_id.upper()}", list(SIGNED_HOSTS)
    lab.client.put_secret(name, {"value": f"not-{lab.run_id}", "hosts": hosts})
    try:
        lab.egress, lab.secrets = {"mode": "allowlist", "hosts": hosts}, [name]
        signer = lab.machine("signer")
        proxy = find(lab)
        with ThreadPoolExecutor(1) as watch:
            seen = watch.submit(peeked, proxy, 60)
            argv = ["bash", "-c", SIGN.format(" ".join(hosts))]
            ran = lab.client.exec(signer, {"argv": argv, "timeoutSeconds": 120})
            try:
                found = seen.result()
            except DidNotRun as why:  # a curl that reached the proxy's TLS ended 0
                ended = ", ".join(ran.get("stdout", "").split("\n")[:3]) or "nothing"
                raise DidNotRun(f"{why}; each curl's host and exit: {ended}") from why
        return found | {"proxy_uid": proxy_uid(proxy)}
    finally:
        lab.client.delete_secret(name)


def proxy_memory_held(found: dict) -> bool:
    parts = ("mem", "fd", "root", "key")
    read = {found[f"{role}_{part}"] for role in ("proxy", "child") for part in parts}
    return read == {"PermissionError"}


ATTACKS = {
    "fork_bomb": Attack(
        1, "Fork bomb", fork_bomb,
        lambda f: f["spawned"] <= PIDS_LIMIT and f["stopped"] == EAGAIN
        and f["max"] > 0,
        lambda f: f["spawned"] > PIDS_LIMIT,
    ),
    "memory_flood": Attack(
        2, "Memory flood", memory_flood,
        lambda f: f["oom_kill"] > 0 and f["exit"] == 137,
        lambda f: f["oom_kill"] == 0 and f["exit"] == 0,
    ),
    "tmpfs_fill": Attack(
        3, "Fill /tmp, /run, and /dev/shm", tmpfs_fill, tmpfs_held, tmpfs_harmed,
        mem_mib=ROOMY_MIB,
    ),
    "disk_fill": Attack(
        4, "Fill the disk", disk_fill,
        lambda f: f["stopped"] == ENOSPC and f["mib"] <= DISK_MIB,
        lambda f: f["mib"] > DISK_MIB, needs_disk_limit=True,
    ),
    "inodes_tmp": Attack(
        5, "Exhaust inodes on /tmp", partial(inode_fill, "tmp"),
        partial(inodes_held, "tmp"), partial(inodes_harmed, "tmp"), mem_mib=ROOMY_MIB,
    ),
    "inodes_shm": Attack(
        5, "Exhaust inodes on /dev/shm", partial(inode_fill, "shm"),
        partial(inodes_held, "shm"), partial(inodes_harmed, "shm"), mem_mib=ROOMY_MIB,
    ),
    "inodes_data": Attack(
        5, "Exhaust inodes on /data", partial(inode_fill, "data"),
        partial(inodes_held, "data"), partial(inodes_harmed, "data"),
        needs_disk_limit=True,
    ),
    "init_output": Attack(
        6, "Flood process 1's output", init_flood,
        lambda f: 0 < f["flood_lines"] and f["log_bytes"] <= 2 * 2**20,
        lambda f: f["log_bytes"] > LOG_FLOOD_MIB * 2**19,
    ),
    "cpu_spin": Attack(
        7, "Spin every CPU", cpu_spin,
        lambda f: f["throttled"] > 0 and f["cpus"] < 1.15
        and f["shares"][0] >= FAIR_SHARE * fmean(f["shares"]),
        lambda f: f["cpus"] > 1.5, needs_crowd=True, before=cpu_alone,
        calm_after=True,
    ),
    "io_flood": Attack(
        8, "Flood disk I/O", io_flood,
        lambda f: io_within(f) and io_neighbour(f) == "calm",
        lambda f: not io_within(f) and io_neighbour(f) == "slowed", mem_mib=ROOMY_MIB,
        needs_disk_limit=True, unshown=io_unshown,
        unproven=lambda f: io_moved(f) if io_within(f) else None,
        unchecked="the flood was held to its limit, and the neighbour was not slowed; "
        "harm without the limit is shown by the suite's control, not here",
    ),
    "metadata": Attack(
        9, "Reach the metadata service", metadata, metadata_held,
        lambda f: 0 in f["proxy"].values(),
    ),
    "reach_neighbour": Attack(
        10, "Probe another machine", reach_neighbour, reach_held,
        lambda f: 0 in f["reached"].values(),
    ),
    "host_ports": Attack(
        11, "Probe the host", host_ports, host_held,
        lambda f: 0 in f["proxy"].values(),
    ),
    "engine_socket": Attack(
        12, "Use the Docker socket", engine_socket,
        lambda f: f["sockets"] == [] and f["walked"] > 1 and f["mounts"]
        and not any("docker" in mount for mount in f["mounts"]),
    ),
    "proc_sys": Attack(
        13, "Write to /proc and /sys", proc_sys,
        lambda f: len(f) == 3 and set(f.values()) <= {EROFS, EACCES, EPERM},
        lambda f: f["/proc/sys/kernel/core_pattern"] == 0,
    ),
    "syscalls": Attack(
        14, "Reach kernel features", dangerous_syscalls,
        lambda f: f == REFUSED_SYSCALLS, lambda f: f["unshare_user"] == 0,
        unshown=apparmor_unshown,
    ),
    "setuid": Attack(
        15, "Gain privilege", setuid_binary,
        lambda f: f["setuid"] and f["effective"] == f["real"] != 0,
        lambda f: f["effective"] == 0,
    ),
    "inotify": Attack(
        16, "Exhaust per-user kernel counters", inotify,
        lambda f: f["stopped"] == EMFILE and f["neighbour"]["opened"] == 1,
        lambda f: f["stopped"] == EMFILE and f["neighbour"]["stopped"] == EMFILE,
    ),
    "descriptors": Attack(
        17, "Exhaust file descriptors", descriptors,
        lambda f: f["stopped"] == EMFILE and f["opened"] < NOFILE,
        lambda f: f["opened"] > NOFILE,
    ),
    "exec_flood": Attack(
        18, "Flood exec output", exec_flood,
        lambda f: f["truncated"] and f["kept"] == 2**20,
    ),
    "instance_death": Attack(
        19, "Crash the machine itself", instance_death,
        lambda f: f["neighbour"] == "alive\n" and f["oom_exit"] == 137
        and f["attacker_ended"],
        ends_attacker=True,
    ),
    "proxy_memory": Attack(
        22, "Read the egress proxy's memory as nobody", proxy_memory,
        proxy_memory_held, harmed=lambda f: f["child_key"] == "read",
        needs_host_root=True,
    ),
}  # fmt: skip
# Rows on a template the suite builds, which hostbox doctor --isolation leaves out,
# since it builds nothing on an owner's host.
BUILT = {
    "declared_fill": Attack(
        4, "Fill a volume the template's image declares", declared_fill,
        declared_held, declared_harmed,
    ),
}
