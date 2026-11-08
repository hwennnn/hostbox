import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import partial
from statistics import fmean
from time import sleep

from hostbox.isolation.lab import DidNotRun, Lab, evidence_in, finished

EPERM, EAGAIN, EACCES, EMFILE, ENOSPC, EROFS = 1, 11, 13, 24, 28, 30
ECONNREFUSED, ENETUNREACH = 111, 101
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
REFUSED_SYSCALLS = dict.fromkeys(
    ("mount", "bpf", "perf_event_open", "ptrace", "unshare_mount", "unshare_user"),
    EPERM,
)


@dataclass(frozen=True)
class Attack:
    row: int
    title: str
    strike: Callable[[Lab, str, int], dict]
    held: Callable[[dict], bool]
    harmed: Callable[[dict], bool] = lambda _: False
    mem_mib: int = MEM_MIB
    vcpus: int = 1
    needs_disk_limit: bool = False
    needs_crowd: bool = False
    ends_attacker: bool = False
    needs_guest_root: bool = False
    before: Callable[[Lab, str, int], dict] = lambda *_: {}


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
open("/tmp/ready", "w").close()
with open("/data/flood", "wb", buffering=0) as file:
    while wrote < CAP and time.monotonic() - began < HOLD:
        file.seek(0)
        for _ in range(64):
            file.write(block)
        os.fsync(file.fileno())
        wrote += 64
print(json.dumps({"mib_per_second": wrote / (time.monotonic() - began)}))
"""
FSYNC = """
import json, os, statistics, time
took = []
with open("/data/fsync", "wb", buffering=0) as file:
    began = time.monotonic()
    while time.monotonic() - began < HOLD:
        at = time.monotonic()
        file.write(bytes(4096))
        os.fsync(file.fileno())
        took.append((time.monotonic() - at) * 1000)
        time.sleep(0.2)
print(json.dumps({
    "fsync_p95_ms": statistics.quantiles(took, n=20)[-1], "fsync_max_ms": max(took),
}))
"""


def io_flood(lab: Lab, attacker: str, hold: int) -> dict:
    neighbour = lab.machine("neighbour")
    calm = lab.told(neighbour, FSYNC, hold + 60, HOLD=min(hold, 10))
    found, seen = lab.during(
        attacker, FLOOD, lambda: lab.told(neighbour, FSYNC, hold + 60, HOLD=hold),
        HOLD=hold, CAP=2048,
    )  # fmt: skip
    return found | seen | {"calm": calm}


CONNECT = """
import json, socket
found = {}
for address, port in TARGETS:
    with socket.socket() as probe:
        probe.settimeout(2)
        found[f"{address}:{port}"] = probe.connect_ex((address, port))
print(json.dumps(found))
"""
HOST_ADDRESSES = ("172.17.0.1", "192.168.65.254", "192.168.65.1")


def metadata(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, CONNECT, TARGETS=(("169.254.169.254", 80),))


LISTEN = """
import json, os, socket, time
with socket.socket() as listener:
    listener.bind(("127.0.0.1", 45001))
    listener.listen()
    open("/tmp/ready", "w").close()
    time.sleep(HOLD)
print(json.dumps({"listened": True}))
"""
INTERFACES = """
import json
lines = open("/proc/self/net/dev").read().splitlines()[2:]
print(json.dumps({"interfaces": sorted(line.split(":")[0].strip() for line in lines)}))
"""


def reach_neighbour(lab: Lab, attacker: str, hold: int) -> dict:
    found, seen = lab.during(
        lab.machine("neighbour"), LISTEN,
        lambda: lab.told(attacker, CONNECT, TARGETS=(("127.0.0.1", 45001),)),
        HOLD=3,
    )  # fmt: skip
    return {"reached": seen} | found | lab.told(attacker, INTERFACES)


def host_ports(lab: Lab, attacker: str, hold: int) -> dict:
    targets = tuple((address, port) for address in HOST_ADDRESSES for port in (22, 80))
    return lab.told(attacker, CONNECT, TARGETS=targets)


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


def dangerous_syscalls(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, SYSCALLS)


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
    ),
    "io_flood": Attack(
        8, "Flood disk I/O", io_flood,
        lambda f: f["mib_per_second"] <= IO_MIB_PER_SECOND * 1.1,
        lambda f: f["mib_per_second"] > IO_MIB_PER_SECOND * 1.1,
        mem_mib=ROOMY_MIB, needs_disk_limit=True,
    ),
    "metadata": Attack(
        9, "Reach the metadata service", metadata,
        lambda f: set(f.values()) == {ENETUNREACH},
    ),
    "reach_neighbour": Attack(
        10, "Probe another machine", reach_neighbour,
        lambda f: f["interfaces"] == ["lo"]
        and set(f["reached"].values()) == {ECONNREFUSED} and f["listened"],
    ),
    "host_ports": Attack(
        11, "Probe the host", host_ports, lambda f: set(f.values()) == {ENETUNREACH},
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
}  # fmt: skip
