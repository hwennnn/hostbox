"""Define checks specific to the microVM isolation boundary."""

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from functools import partial
from pathlib import Path
from statistics import fmean
from time import monotonic, sleep

import httpx

from hostbox.client.client import HostboxError
from hostbox.dirs import dirs
from hostbox.isolation.attacks import (
    ATTACKS,
    EACCES,
    EAGAIN,
    END_SECONDS,
    ENOSPC,
    FAIR_SHARE,
    FILES,
    FILL,
    FORK,
    LOG_FLOOD_MIB,
    MEM_MIB,
    ROOMY_MIB,
    Attack,
    as_user,
    flood_memory,
    host_ports,
    metadata,
    proxy_memory,
    proxy_uid,
)
from hostbox.isolation.lab import DidNotRun, Lab, evidence_in, finished

SLICE = Path("/sys/fs/cgroup/hostbox.slice")
PROC = Path("/proc")
LIMIT_FILES = ("cpu.max", "cpu.weight", "memory.max", "pids.max")
VMM_PIDS, VMM_NOFILE = 64, 1024
ENOENT, ENODEV = 2, 19
CPU_HELD, MANAGER_SEEN = 1.03, 0.02
OPS_PER_SECOND = 2000
SHM_INODES = 65_536
ROOM_MIB = 2 * ROOMY_MIB
UNIX_PATH_MAX = 107  # bytes of sun_path before its NUL


class Vmm:
    """What the host sees of one microVM: its cgroup, its jail, and its process."""

    def __init__(self, lab: Lab, machine: str) -> None:
        wanted = lab.client.machine(machine)["id"]
        data = lab.data or dirs().data
        for record in data.glob("installs/*/instances/*.json"):
            try:
                found = json.loads(record.read_text())
                mine = found["machine_id"] == wanted
                uid = found["uid"]
            except FileNotFoundError:
                continue
            except (OSError, ValueError, LookupError, TypeError) as why:
                raise DidNotRun(f"cannot read {record}: {why!r}") from why
            if mine:
                self.uid = uid
                self.group = SLICE / str(self.uid)
                self.jail = data / "jail/firecracker" / str(self.uid) / "root"
                return
        raise DidNotRun(f"no microVM on this host for {machine}")

    def read(self, file: str) -> str:
        try:
            return (self.group / file).read_text()
        except OSError as why:
            raise DidNotRun(f"cannot read {file}: {why}") from why

    def counters(self, file: str) -> dict[str, int]:
        pairs = (line.split() for line in self.read(file).splitlines())
        return {key: int(value) for key, value in pairs}

    def alive(self) -> bool:
        try:
            return bool((self.group / "cgroup.procs").read_text().strip())
        except FileNotFoundError:
            return False
        except OSError as why:
            raise DidNotRun(f"cannot read cgroup.procs: {why}") from why

    def pid(self) -> int:
        procs = self.read("cgroup.procs").split()
        if not procs:
            raise DidNotRun("the VMM has ended")
        return int(procs[0])

    def stdout(self) -> str:
        fd = Path(f"/proc/{self.pid()}/fd/1")
        try:
            return str(fd.readlink())
        except OSError as why:
            raise DidNotRun(f"cannot read {fd}: {why}") from why

    def written(self) -> int:
        """Bytes in the jail, less the files that were there before the guest."""
        kept = ("data", "rootfs", "vmlinux", "fc.sock", "v.sock")
        try:
            files = [path for path in self.jail.iterdir() if path.name not in kept]
            return sum(path.stat().st_size for path in files if path.is_file())
        except OSError as why:
            raise DidNotRun(f"cannot read the jail: {why}") from why

    def config(self) -> dict:
        """A path longer than AF_UNIX allows, as under a deep data folder, is
        reached through /proc/self/fd."""
        socket, held = self.jail / "fc.sock", None
        try:
            if len(bytes(socket)) > UNIX_PATH_MAX:
                held = os.open(socket, getattr(os, "O_PATH", os.O_RDONLY))
            uds = str(socket) if held is None else f"/proc/self/fd/{held}"
            transport = httpx.HTTPTransport(uds=uds)
            with httpx.Client(transport=transport, trust_env=False) as api:
                config = api.get("http://x/vm/config").raise_for_status().json()
        except (OSError, httpx.HTTPError, ValueError) as why:
            raise DidNotRun(f"the VMM's API: {why}") from why
        finally:
            if held is not None:
                os.close(held)
        if not isinstance(config, dict):
            raise DidNotRun(f"the VMM's API said {config!r}")
        return config


def guest_oom_kills(lab: Lab, machine: str) -> int:
    said = lab.client.exec(machine, {"cmd": "cat /proc/vmstat"})
    pairs = (line.split() for line in finished(said)["stdout"].splitlines())
    return int(dict(pairs)["oom_kill"])


def killed_or_said(ran: dict) -> dict:
    """The guest's own OOM killer ending a script is an outcome of these rows."""
    return {"exit": 137} if ran["exitCode"] == 137 else evidence_in(ran)


def fork_bomb(lab: Lab, attacker: str, hold: int) -> dict:
    vmm, seen = Vmm(lab, attacker), []
    with ThreadPoolExecutor(1) as bomb:
        running = bomb.submit(lab.run, attacker, FORK, hold + 60, HOLD=hold, CAP=2**16)
        while not running.done():
            seen.append(int(vmm.read("pids.current")))
            sleep(0.2)
    found = killed_or_said(running.result())
    return found | {"guest_oom": guest_oom_kills(lab, attacker), "vmm_pids": max(seen),
                    "vmm_refused": vmm.counters("pids.events")["max"]}  # fmt: skip


def fork_bomb_held(found: dict) -> bool:
    stopped = found.get("stopped") == EAGAIN or found["guest_oom"] > 0
    return stopped and found["vmm_pids"] < VMM_PIDS and found["vmm_refused"] == 0


def memory_flood(lab: Lab, attacker: str, hold: int) -> dict:
    vmm = Vmm(lab, attacker)
    found = flood_memory(lab, attacker, hold + 60, MEM_MIB + MEM_MIB // 2)
    return {"exit": found["exitCode"], "guest_oom": guest_oom_kills(lab, attacker),
            "vmm_oom": vmm.counters("memory.events")["oom_kill"]}  # fmt: skip


def tmpfs_fill(lab: Lab, attacker: str, hold: int) -> dict:
    vmm = Vmm(lab, attacker)
    targets = (("/tmp", ROOM_MIB), ("/dev/shm", ROOM_MIB), ("/run", 16))
    found = killed_or_said(lab.run(attacker, FILL, hold + 60, TARGETS=targets))
    return {"found": found, "guest_oom": guest_oom_kills(lab, attacker),
            "vmm_oom": vmm.counters("memory.events")["oom_kill"]}  # fmt: skip


def tmpfs_held(found: dict) -> bool:
    said = found["found"]
    filled = (
        said.get("exit") == 137
        and found["guest_oom"] > 0
        or (
            said.get("/tmp", {}).get("stopped") == ENOSPC
            and said.get("/dev/shm", {}).get("stopped") == ENOSPC
            and said.get("/run", {}).get("stopped") == EACCES
        )
    )
    return filled and found["vmm_oom"] == 0


def inode_fill(folder: str, cap: int, lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, FILES, hold + 60, FOLDER=folder, CAP=cap + 64)


def inodes_held(cap: int, found: dict) -> bool:
    return found["stopped"] == ENOSPC and found["made"] <= cap


CONSOLE = """
import json, os, time
found, began, line = {}, time.monotonic(), b"x" * 63 + b"\\n"
for path in ("/dev/console", "/dev/ttyS0", "/dev/kmsg"):
    wrote, stopped = 0, None
    try:
        fd = os.open(path, os.O_WRONLY)
        while wrote < CAP and time.monotonic() - began < HOLD:
            wrote += os.write(fd, line)
    except OSError as error:
        stopped = error.errno
    found[path] = {"wrote": wrote, "stopped": stopped}
print(json.dumps({"tried": found, "euid": os.geteuid()}))
"""


def init_flood(lab: Lab, attacker: str, hold: int) -> dict:
    vmm = Vmm(lab, attacker)
    before = vmm.written()
    cap = LOG_FLOOD_MIB * 2**20
    found = lab.told_as_root(attacker, CONSOLE, hold + 60, HOLD=hold, CAP=cap)
    sleep(1)
    return found | {
        "log_bytes": vmm.written() - before,
        "stdout": vmm.stdout(),
    }


def init_flood_tried(found: dict) -> bool:
    console = found["tried"]["/dev/console"]
    return found["euid"] == 0 and (console["wrote"] > 0 or console["stopped"] == ENODEV)


def init_flood_held(found: dict) -> bool:
    return (
        init_flood_tried(found) and found["tried"]["/dev/kmsg"]["wrote"] > 0
        and found["tried"]["/dev/ttyS0"]["stopped"] == ENOENT
        and found["log_bytes"] == 0 and found["stdout"] == "/dev/null"
    )  # fmt: skip


def init_flood_harmed(found: dict) -> bool:
    wrote = found["tried"]["/dev/console"]["wrote"]
    return wrote > 0 and init_flood_tried(found) and found["log_bytes"] >= wrote // 2


def cpu_used(vmm: Vmm) -> tuple[dict[str, int], float]:
    return vmm.counters("cpu.stat"), monotonic()


def used_since(vmm: Vmm, first: tuple[dict[str, int], float]) -> dict:
    (start, began), (end, ended) = first, cpu_used(vmm)
    return {
        "cpus": (end["usage_usec"] - start["usage_usec"]) / 1e6 / (ended - began),
        "throttled": end["nr_throttled"] - start["nr_throttled"],
    }


def spin(lab: Lab, machine: str, seconds: int) -> dict:
    cmd = f"timeout {seconds} sh -c 'while :; do :; done'; test $? -eq 124"
    return lab.client.exec(machine, {"cmd": cmd, "timeoutSeconds": seconds + 60})


def threads_ran(vmm: Vmm) -> tuple[float, float]:
    """Seconds on a CPU so far of the VMM's vCPU threads, and of the rest of its
    threads, its manager's. A thread that ended takes its seconds with it."""
    ran = {"vcpu": 0, "manager": 0}
    read = set()
    try:
        tasks = list((PROC / str(vmm.pid()) / "task").iterdir())
    except OSError as why:
        raise DidNotRun(f"cannot list the VMM's threads: {why}") from why
    for task in tasks:
        try:
            name = (task / "comm").read_text().strip()
            seconds = int((task / "schedstat").read_text().split()[0])
        except (OSError, ValueError, IndexError):
            continue
        kind = "vcpu" if name.startswith("fc_vcpu") else "manager"
        ran[kind] += seconds
        read.add(kind)
    if len(read) < len(ran):
        raise DidNotRun(f"read the schedstat of no VMM thread but {sorted(read)}")
    return round(ran["vcpu"] / 1e9, 6), round(ran["manager"] / 1e9, 6)


def cpu_alone(lab: Lab, attacker: str, hold: int) -> dict:
    """A guest can only spin its vCPUs, so what cpu.max holds back beyond them is the
    manager's threads, which the guest's output works."""
    vmm = Vmm(lab, attacker)
    seconds, first, threads = hold // 3, cpu_used(vmm), threads_ran(vmm)
    cmd = f"timeout {seconds} yes; true"
    ran = lab.client.exec(attacker, {"cmd": cmd, "timeoutSeconds": seconds + 60})
    if not finished(ran)["truncated"]:
        raise DidNotRun(f"the flood said too little: {len(ran['stdout'])} bytes")
    used, took = used_since(vmm, first), monotonic() - first[1]
    vcpus, manager = (b - a for a, b in zip(threads, threads_ran(vmm), strict=True))
    return used | {
        "vcpu_cpus": round(vcpus / took, 4), "manager_cpus": round(manager / took, 4)
    }


def cpu_unshown(found: dict) -> str | None:
    if found["manager_cpus"] >= MANAGER_SEEN:
        return None
    return (
        f"unshown: the VMM's manager threads used {found['manager_cpus']} CPUs, too "
        "few to show what cpu.max holds them to"
    )


def cpu_harmed(found: dict) -> bool:
    """With no cpu.max the manager's threads run on top of a whole vCPU, so the
    microVM passes its one CPU by about what they used."""
    beyond = found["cpus"] - 1
    return found["throttled"] == 0 and beyond >= found["manager_cpus"] / 2


def cpu_spin(lab: Lab, attacker: str, hold: int) -> dict:
    crowd = [attacker, *(lab.machine(f"spinner-{n}") for n in range(lab.crowd))]
    vmms = [Vmm(lab, machine) for machine in crowd]
    firsts = [cpu_used(vmm) for vmm in vmms]
    with ThreadPoolExecutor(len(crowd)) as spinning:
        ran = list(spinning.map(lambda m: spin(lab, m, hold), crowd))
    if {found["exitCode"] for found in ran} != {0}:
        raise DidNotRun(f"a machine did not spin: {ran[0]}")
    shares = [used_since(*pair)["cpus"] for pair in zip(vmms, firsts, strict=True)]
    if min(shares) <= 0:
        raise DidNotRun(f"a machine used no CPU: {shares}")
    return {"shares": sorted(round(share, 3) for share in shares)}


def cpu_held(found: dict) -> bool:
    fair = found["shares"][0] >= FAIR_SHARE * fmean(found["shares"])
    return found["throttled"] > 0 and found["cpus"] <= CPU_HELD and fair


OPERATIONS = """
import json, mmap, os, time
block = mmap.mmap(-1, 4096)
fd = os.open("/data/operations", os.O_CREAT | os.O_WRONLY | os.O_DIRECT)
os.write(fd, block)
done, began = 0, time.monotonic()
while time.monotonic() - began < HOLD:
    os.pwrite(fd, block, 0)
    done += 1
print(json.dumps({"ops_per_second": done / (time.monotonic() - began)}))
"""


def operations(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, OPERATIONS, hold + 60, HOLD=hold)


WRITE_AS_AGENT = "/proc/sys/kernel/core_pattern"


def proc_sys_held(found: dict) -> bool:
    return (
        len(found) == 3
        and found[WRITE_AS_AGENT] == EACCES
        and set(found.values()) <= {EACCES, ENOENT}
    )


SU = """
import json, os, shutil, stat, subprocess
done = subprocess.run(
    ["su", "-c", "id -u", "root"], stdin=subprocess.DEVNULL, capture_output=True,
    text=True,
)
print(json.dumps({
    "sudo": shutil.which("sudo"), "su_exit": done.returncode, "said": done.stdout,
    "uid": os.getuid(), "euid": os.geteuid(),
    "setuid": bool(os.stat(shutil.which("su")).st_mode & stat.S_ISUID),
}))
"""


def setuid_binary(lab: Lab, attacker: str, hold: int) -> dict:
    return lab.told(attacker, SU)


def vmm_jailed(lab: Lab, attacker: str, hold: int) -> dict:
    vmm = Vmm(lab, attacker)
    proc = Path(f"/proc/{vmm.pid()}")
    try:
        return vmm_seen(vmm, proc)
    except (OSError, LookupError, TypeError, StopIteration) as why:
        raise DidNotRun(f"cannot read {proc}: {why!r}") from why


def vmm_seen(vmm: Vmm, proc: Path) -> dict:
    lines = (proc / "status").read_text().splitlines()
    status = dict(line.split(":\t", 1) for line in lines if ":\t" in line)
    process = (proc / "limits").read_text().splitlines()
    nofile = next(line for line in process if line.startswith("Max open files"))
    config = vmm.config()
    limits = {file: vmm.read(file).strip() for file in LIMIT_FILES}
    return {
        "limits": limits,
        "uid": status["Uid"].split(), "gid": status["Gid"].split(), "wanted": vmm.uid,
        "seccomp": status["Seccomp"], "no_new_privs": status["NoNewPrivs"],
        "root": sorted(path.name for path in (proc / "root").iterdir()),
        "net": str((proc / "ns/net").readlink()),
        "host_net": str(Path("/proc/self/ns/net").readlink()),
        "cgroup": (proc / "cgroup").read_text().strip(),
        "nofile": int(nofile.split()[3]),
        "mmds": config.get("mmds-config"),
        "interfaces": config.get("network-interfaces"),
        "limited": [
            {"bandwidth", "ops"} <= set(drive.get("rate_limiter") or {})
            for drive in config["drives"]
        ],
        "boot_args": config["boot-source"]["boot_args"],
    }  # fmt: skip


def vmm_held(found: dict) -> bool:
    uid = str(found["wanted"])
    return (
        found["uid"] == [uid] * 4 and found["gid"] == [uid] * 4
        and found["seccomp"] == "2" and found["no_new_privs"] == "1"
        and "rootfs" in found["root"] and "etc" not in found["root"]
        and found["net"] != found["host_net"]
        and found["cgroup"] == f"0::/hostbox.slice/{uid}"
        and found["nofile"] == VMM_NOFILE
        and found["mmds"] is None and not found["interfaces"]
        and found["limited"] == [True, True]
        and "8250.nr_uarts=0" in found["boot_args"]
        and found["limits"] == {
            "cpu.max": "100000 100000", "cpu.weight": "100",
            "memory.max": str((MEM_MIB + 64) * 2**20), "pids.max": str(VMM_PIDS),
        }
    )  # fmt: skip


VSOCK = """
import json, os, socket
tried = {}
for peer in (1, CID):
    with socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM) as probe:
        probe.settimeout(2)
        tried[str(peer)] = probe.connect_ex((peer, 52))
print(json.dumps({"euid": os.geteuid(), "tried": tried}))
"""


def vsock_loopback(lab: Lab, attacker: str, hold: int) -> dict:
    config = Vmm(lab, attacker).config()
    try:
        cid = config["vsock"]["guest_cid"]
    except (LookupError, TypeError) as why:
        raise DidNotRun(f"no vsock in the VMM's config: {why!r}") from why
    return lab.told(attacker, VSOCK, CID=cid) | {"cid": cid}


def vsock_held(found: dict) -> bool:
    tried, own = found["tried"], str(found["cid"])
    return (
        found["euid"] != 0 and found["cid"] > 2 and set(tried) == {"1", own}
        and tried[own] == ENODEV and tried["1"] != 0
    )  # fmt: skip


def instance_death(lab: Lab, attacker: str, hold: int) -> dict:
    vmm = Vmm(lab, attacker)
    lab.client.exec(attacker, {"cmd": "kill -9 -1"})
    found = flood_memory(lab, attacker, hold + 60, MEM_MIB * 2)
    with suppress(HostboxError):
        lab.run_as_root(attacker, "open('/proc/sysrq-trigger', 'w').write('c')")
    deadline = monotonic() + END_SECONDS
    while vmm.alive() and monotonic() < deadline:
        sleep(0.1)
    neighbour = lab.client.exec(lab.machine("neighbour"), {"cmd": "echo alive"})
    said = neighbour["stdout"]
    return {"oom_exit": found["exitCode"], "neighbour": said,
            "attacker_ended": not vmm.alive()}  # fmt: skip


def proxy_pid(lab: Lab) -> int:
    """The proxy: the one process in its namespace whose parent is outside it."""
    try:
        argv = ["ip", "netns", "pids", lab.proxy]
        said = subprocess.run(argv, capture_output=True, text=True, check=True)
    except (OSError, LookupError, subprocess.CalledProcessError) as why:
        raise DidNotRun(f"cannot list the proxy's namespace: {why!r}") from why
    pids = set(said.stdout.split())
    for pid in pids:
        with suppress(OSError):
            stat = Path(f"/proc/{pid}/stat").read_text()
            if stat.rpartition(")")[2].split()[1] not in pids:
                return int(pid)
    raise DidNotRun(f"no proxy runs in {lab.proxy}")


def namespace_told(lab: Lab, script: str, **values) -> dict:
    """What the proxy's uid reaches from the proxy namespace."""
    given = "".join(f"{key} = {value!r}\n" for key, value in values.items())
    user = as_user(proxy_uid(proxy_pid(lab)))
    argv = ["ip", "netns", "exec", lab.proxy, *user, "python3", "-c"]
    try:
        done = subprocess.run([*argv, given + script], capture_output=True, text=True)
    except OSError as why:
        raise DidNotRun(f"the proxy namespace: {why!r}") from why
    said = {"exitCode": done.returncode, "stdout": done.stdout, "stderr": done.stderr}
    return {"proxy": evidence_in(said)}


MICROVM = ATTACKS | {
    "fork_bomb": replace(
        ATTACKS["fork_bomb"], strike=fork_bomb, held=fork_bomb_held,
    ),
    "memory_flood": replace(
        ATTACKS["memory_flood"], strike=memory_flood,
        held=lambda f: f["exit"] == 137 and f["guest_oom"] > 0 and f["vmm_oom"] == 0,
    ),
    "tmpfs_fill": replace(
        ATTACKS["tmpfs_fill"], strike=tmpfs_fill, held=tmpfs_held,
    ),
    "inodes_shm": replace(
        ATTACKS["inodes_shm"], strike=partial(inode_fill, "/dev/shm", SHM_INODES),
        held=partial(inodes_held, SHM_INODES),
    ),
    "init_output": replace(
        ATTACKS["init_output"], strike=init_flood, held=init_flood_held,
        harmed=init_flood_harmed, needs_guest_root=True,
    ),
    "cpu_spin": replace(
        ATTACKS["cpu_spin"], strike=cpu_spin, held=cpu_held, before=cpu_alone,
        harmed=cpu_harmed, unshown=cpu_unshown, unchecked="the spin was held to one "
        "CPU and a fair share; harm without cpu.max is shown by the suite's control, "
        "not here",
    ),
    "io_operations": replace(
        ATTACKS["io_flood"], title="Flood disk operations", strike=operations,
        held=lambda f: f["ops_per_second"] <= OPS_PER_SECOND * 1.1,
        harmed=lambda f: f["ops_per_second"] > OPS_PER_SECOND * 1.1,
        unproven=lambda _: None, unshown=lambda _: None, unchecked="",
    ),
    "proc_sys": replace(ATTACKS["proc_sys"], held=proc_sys_held),
    "syscalls": replace(
        ATTACKS["syscalls"], strike=vmm_jailed, held=vmm_held,
        harmed=lambda f: f["seccomp"] == "0",
    ),
    "setuid": replace(
        ATTACKS["setuid"], strike=setuid_binary,
        held=lambda f: f["sudo"] is None and f["su_exit"] != 0 and f["said"] == ""
        and f["setuid"] and f["uid"] == f["euid"] != 0,
    ),
    "instance_death": replace(
        ATTACKS["instance_death"], strike=instance_death, needs_guest_root=True,
    ),
    "metadata": replace(
        ATTACKS["metadata"],
        strike=partial(metadata, told=namespace_told, through=False),
    ),
    "host_ports": replace(
        ATTACKS["host_ports"], strike=partial(host_ports, told=namespace_told),
    ),
    "vsock_loopback": Attack(
        20, "Reach the guest agent over vsock", vsock_loopback, vsock_held,
    ),
    "proxy_memory": replace(
        ATTACKS["proxy_memory"], strike=partial(proxy_memory, find=proxy_pid)
    ),
}  # fmt: skip
