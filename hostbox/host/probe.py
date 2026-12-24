"""Collect host facts for installation and diagnostics."""

import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from hostbox.egress.docker import NAME as PROXY
from hostbox.host.box import environment
from hostbox.host.down import why_down
from hostbox.host.own import POOL_IMAGE, POOL_UNIT
from hostbox.host.plan import VmCheck, saved_pool
from hostbox.host.units import FIREWALL_PATH, GUEST_SLICE, PINNED, PINS
from hostbox.runtime.uid_claims import UidBlock, configured

GET_API_VERSION = 0xAE00
PORT = 8817
METADATA = ("169.254.169.254", 80)
HOSTBOXD = "hostboxd"
DATA = "/var/lib/hostbox"
LISTEN = "0A"
LLMNR = 5355
# systemd-resolved's own binary: a process's name it may set itself, its exe it may not
RESOLVED = {f"{lib}/systemd/systemd-resolved" for lib in ("/usr/lib", "/lib")}
DIRTY = ("bytes", "background_bytes", "ratio", "background_ratio")
TABLE = ("nft", "list", "table", "inet", "hostbox")
ENGINE_VERSION = ("docker", "version", "--format", "{{.Server.Version}}")
CLIENT = ("docker", "--version")
INSPECT_PID = ("docker", "inspect", "--format", "{{.State.Pid}}")
ENGINE_UNIT = ("systemctl", "show", "--property=LoadState", "--value", "docker.service")
SNAP_UNIT = ENGINE_UNIT[:-1] + ("snap.docker.dockerd.service",)  # Docker's snap
ENGINE_ROOT = ("docker", "info", "--format", "{{.DockerRootDir}}")
SNAP_ROOT = "/var/snap/docker/"  # where the snap's engine keeps its data
SCRATCH = ("unshare", "--net", "sh", "-c", f'nft -f "$0" && {" ".join(TABLE)}')
LABELS = ("hostbox.install", "hostbox.helper", "hostbox.hold")
CONTAINERS = ("docker", "ps", "--format", "\t".join(
    ["{{.Names}}", *(f'{{{{.Label "{label}"}}}}' for label in LABELS)]
))  # fmt: skip
APPLE_VM = ("Apple Inc.", "Apple Virtualization Generic Platform")


@dataclass(frozen=True)
class HostFacts:
    mem_total_mib: int | None
    mem_available_mib: int | None
    cpus: int
    disk_free_gib: int
    kvm_failed: VmCheck | None
    virt: str
    system: str
    uid: str
    arch: str
    systemd: bool
    cgroup_controllers: frozenset[str]
    distribution: str
    docker_version: str
    tailscale_running: bool
    port_holder: str
    install_id: str
    metadata_reachable: bool
    containers: tuple[str, ...]
    memory_users: tuple[tuple[str, int], ...]
    docker_denied: bool
    quota_mount: bool
    kvm_denied: bool = False
    docker_engine: bool = False
    docker_snap: bool = False
    install_denied: bool = False
    passwd: str = ""
    group: str = ""
    subuid: str = ""
    subgid: str = ""
    data_mounted: bool = False
    pool_gib: int = 0
    apple_vm: bool = False
    runtime: str = ""
    dedicated: bool = False
    dirty_limits: bool = True
    data_empty: bool = False
    guest_uids: UidBlock | None = None
    swap_total_mib: int = 0
    swap_used_mib: int = 0
    listening: tuple[int, ...] = ()
    dirty: tuple[int, ...] = (64 * 2**20, 16 * 2**20, 20, 10)
    dirty_file: str = ""
    dirty_held: bool | None = None
    dirty_fresh: bool = False
    ip_forward: bool = True
    nftables_flushes: bool = False
    pool_choice: int = 0
    mem_choice: int = 0
    hostboxd: str = ""
    firewall: str = ""
    firewall_wanted: str = ""
    disk_free_mib: int | None = None
    needrestart: str | None = None  # The mode needrestart's config gives, "?" unread
    nat_missing: str = ""
    guests_mib: int | None = 0
    own_mib: int = 0
    claims: tuple[str, int, int, int] | None = None
    hostboxd_uid: str = ""
    slice_live: tuple[str, str] = ("", "")
    slice_wanted: tuple[int, int] = (0, 0)
    slice_pins: tuple[str, ...] = ()


def docker_engine(client: str, unit: str) -> bool:
    """Docker's engine is installed, answering or not: Docker's own client, and a
    docker.service that systemd has loaded. A `docker` command alone is no engine."""
    return client.startswith("Docker version") and unit.strip() == "loaded"


def docker_snap(engine: str, run: Callable[[Sequence[str]], str]) -> bool:
    """The engine that answers on the socket hostbox uses is Docker's snap, by where
    it says it keeps its data; with none answering, or one that will not say where,
    the snap's unit is loaded."""
    if root := run(ENGINE_ROOT).strip() if engine else "":
        return root.startswith(SNAP_ROOT)
    return run(SNAP_UNIT).strip() == "loaded"


def command(argv: Sequence[str]) -> str:
    try:
        # An install is on Linux; doctor on a Mac asks the engine its owner uses.
        env = environment(argv) if sys.platform == "linux" else None
        done = subprocess.run(argv, capture_output=True, text=True, timeout=10, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout if done.returncode == 0 else ""


def probe(
    root: Path = Path("/"),
    run: Callable[[Sequence[str]], str] = command,
    port: int = PORT,
    metadata: tuple[str, int] = METADATA,
) -> HostFacts:
    meminfo, proc = _text(root / "proc/meminfo"), root / "proc"
    # Read with meminfo, before the slow probes: the two are added together.
    guests = guests_mib(root / "sys/fs/cgroup" / GUEST_SLICE)
    config = _config(_text(root / "etc/hostbox/config.toml"))
    uid, install_id = run(("id", "-u")).strip(), _text(root / "etc/hostbox/install_id")
    docker = config.get("runtime") == "docker"
    own = _own_mib(root, run, install_id.strip() if docker else "")
    holder = _port_holder(proc, port)
    client = run(CLIENT)  # podman-docker's answers `docker version` with podman's
    engine = "" if client.startswith("podman") else run(ENGINE_VERSION).strip()
    free_mib = _free_mib(root / "var/lib/hostbox")
    return HostFacts(
        mem_total_mib=_mib(meminfo, "MemTotal"),
        mem_available_mib=_mib(meminfo, "MemAvailable"),
        cpus=os.process_cpu_count() or 1,
        disk_free_gib=free_mib // 1024,
        disk_free_mib=free_mib,
        kvm_failed=_kvm_failed(root / "dev/kvm"),
        virt=run(("systemd-detect-virt", "--vm")).strip() or "none",
        system=run(("uname", "-s")).strip(),
        uid=uid,
        arch=run(("uname", "-m")).strip(),
        systemd=(root / "run/systemd/system").exists(),
        cgroup_controllers=frozenset(
            _text(root / "sys/fs/cgroup/cgroup.controllers").split()
        ),
        distribution=_distribution(_text(root / "etc/os-release")),
        docker_version=engine,
        tailscale_running=bool(
            re.search(
                r'"BackendState":\s*"Running"', run(("tailscale", "status", "--json"))
            )
        ),
        port_holder=holder,
        install_id=install_id.strip(),
        metadata_reachable=_connects(metadata),
        containers=_others(run(CONTAINERS), install_id.strip()),
        memory_users=_memory_users(proc),
        docker_denied=_denied(root / "var/run/docker.sock"),
        docker_engine=docker_engine(client, run(ENGINE_UNIT)),
        docker_snap=docker_snap(engine, run),
        quota_mount=limits_disks(_text(proc / "self/mountinfo")),
        kvm_denied=_denied(root / "dev/kvm"),
        install_denied=_closed(root / "etc/hostbox"),
        passwd=_text(root / "etc/passwd"),
        group=_text(root / "etc/group"),
        subuid=_text(root / "etc/subuid"),
        subgid=_text(root / "etc/subgid"),
        data_mounted=bool(_mount_at_data(_text(proc / "self/mountinfo"))),
        pool_gib=_pool_gib(root),
        apple_vm=in_apple_vm(root),
        runtime=str(config.get("runtime", "")),
        dedicated=isinstance(pool := config.get("pool"), dict)
        and pool.get("dedicated") is True,
        mem_choice=chosen_mem(config),
        data_empty=_empty(root / DATA.lstrip("/")),
        guest_uids=configured(config) if config.get("runtime") else None,
        swap_total_mib=(swap := _mib(meminfo, "SwapTotal") or 0),
        swap_used_mib=swap - (_mib(meminfo, "SwapFree") or 0),
        listening=_listening(proc),
        dirty=tuple(int(_text(proc / f"sys/vm/dirty_{name}") or 0) for name in DIRTY),
        dirty_file=_text(root / "etc/sysctl.d/90-hostbox.conf"),
        dirty_held=held_writes(config),
        needrestart=_needrestart(root / "etc/needrestart/needrestart.conf", run),
        ip_forward=_text(proc / "sys/net/ipv4/ip_forward").strip() == "1",
        nftables_flushes="flush ruleset" in _text(root / "etc/nftables.conf")
        and run(("systemctl", "is-enabled", "nftables.service")).strip() == "enabled",
        hostboxd=why_down(run, uid == "0") if install_id.strip() else "",
        firewall=install_id and run(TABLE),
        firewall_wanted=install_id and run((*SCRATCH, f"{root}{FIREWALL_PATH}")),
        nat_missing=install_id.strip() and _nat_missing(root, run, install_id.strip()),
        guests_mib=guests,
        own_mib=own,
        claims=_claims(root, root / "run/hostbox"),
        hostboxd_uid=_uid_of(holder, _listeners_on(proc, port)),
        slice_live=_slice_live(root / "sys/fs/cgroup" / GUEST_SLICE),
        slice_wanted=_slice_wanted(config),
        slice_pins=tuple(
            path
            for pins in PINS
            for name in PINNED
            if os.path.lexists(root / (path := f"{pins}/50-{name}.conf").lstrip("/"))
        ),
    )


# needrestart's config is Perl, which reads conf.d/ itself, so Perl reads it here.
# Under strict, a config that reads needrestart's own variables cannot compile here,
# so its mode is "?", not a guess.
NEEDRESTART = ("perl", "-e", 'our %nrconf; open(my $f, "<", $ARGV[0]) or exit; '
               'my $code = do { local $/; <$f> }; eval "use strict; $code; 1" '
               'or print "?" and exit; print "=" . ($nrconf{restart} // "")')


def _needrestart(conf: Path, run: Callable[[Sequence[str]], str]) -> str | None:
    """The restart mode needrestart's config gives, as needrestart reads it: None
    with no needrestart, "" for its default, and "?" where Perl could not tell."""
    if not conf.is_file():
        return None
    said = run((*NEEDRESTART, str(conf)))
    return said[1:] if said.startswith("=") else "?"


def _slice_live(slice_: Path) -> tuple[str, str]:
    """The `memory.max` and `cpuset.cpus` the running slice enforces, or empty."""
    return _text(slice_ / "memory.max").strip(), _text(slice_ / "cpuset.cpus").strip()


def _slice_wanted(config: dict) -> tuple[int, int]:
    """The slice's `MemoryMax` in MiB and its CPUs, as the config gives them."""
    try:
        pool = saved_pool(config["pool"], config["limits"])
    except (KeyError, TypeError):
        return 0, 0
    return pool.slice_memory_max_mib, pool.slice_cpus


def _claims(root: Path, run: Path) -> tuple[str, int, int, int] | None:
    """The folder hostboxd must write a uid claim in: uids, or with none its parent."""
    for path in (run / "uids", run):
        try:
            found = path.lstat()
        except OSError:
            continue
        return f"/{path.relative_to(root)}", found.st_uid, found.st_gid, found.st_mode
    return None


def _nat_missing(root: Path, run: Callable[[Sequence[str]], str], install: str) -> str:
    """The egress NAT table's name where the proxy namespace is up and nft lists no
    such table: an allowlist machine on Firecracker then has no route out."""
    name = f"hostbox-egress-{install}"
    held = (root / "run/netns" / name).exists()
    return name if held and not run(("nft", "list", "table", "ip", name)) else ""


def guests_mib(slice_: Path) -> int | None:
    """What guests hold that `MemAvailable` lacks: the slice's memory less its page
    cache, which `MemAvailable` counts as available. None where it cannot be read."""
    if not slice_.is_dir():
        return 0
    try:
        current = int((slice_ / "memory.current").read_text())
        lines = (slice_ / "memory.stat").read_text().splitlines()
        rows = (line.split() for line in lines)
        stat = {row[0]: int(row[1]) for row in rows if len(row) == 2}
        cache = stat["active_file"] + stat["inactive_file"]
    except (OSError, ValueError, KeyError):
        return None
    return max(current - cache, 0) // 2**20


def _own_mib(root: Path, run: Callable[[Sequence[str]], str], docker_id: str) -> int:
    """What hostboxd and, on Docker, the egress proxy hold that `MemAvailable` lacks,
    each read as the slice is, and 0 where it cannot be read."""
    cgroups = [root / "sys/fs/cgroup/system.slice/hostboxd.service"]
    pid = docker_id and run((*INSPECT_PID, f"{PROXY}-{docker_id}")).strip()
    if pid and pid != "0":
        line = _text(root / "proc" / pid / "cgroup").strip()
        cgroups += [root / "sys/fs/cgroup" / line.partition("::/")[2]] * bool(line)
    return sum(guests_mib(path) or 0 for path in cgroups)


def sampled(facts: HostFacts, meminfo: str) -> HostFacts:
    """The facts with memory as `/proc/meminfo` read earlier gave it, as install.sh
    reads it before its unpack: the install's own writes would leave less. Only its
    `MemAvailable` is taken, only where no guest holds memory, whose use now would be
    added back to a reading from before it, and only from a reading of this host's
    `MemTotal` that is no more than it; anything else keeps what the probe read."""
    total, available = _mib(meminfo, "MemTotal"), _mib(meminfo, "MemAvailable")
    if (
        facts.guests_mib != 0 or facts.mem_total_mib is None
        or total is None or available is None
        or abs(total - facts.mem_total_mib) > facts.mem_total_mib // 100
        or available > total
    ):  # fmt: skip
        return facts
    return replace(facts, mem_available_mib=available)


def _listening(proc: Path) -> tuple[int, ...]:
    """TCP ports something listens on, but SSH, a DNS stub, hostboxd, a port the
    kernel picked, as Ubuntu's containerd has on loopback, and systemd-resolved's
    LLMNR, as on a fresh Debian 12."""
    rows = (_text(proc / "net/tcp") + _text(proc / "net/tcp6")).splitlines()
    picked = _text(proc / "sys/net/ipv4/ip_local_port_range") or "32768 60999"
    low, high = map(int, picked.split())
    found = {
        int(row[1].rpartition(":")[2], 16)
        for row in (line.split() for line in rows)
        if row[3:4] == [LISTEN]
    }
    llmnr = {LLMNR} if LLMNR in found and _holders(proc, LLMNR) <= RESOLVED else set()
    return tuple(sorted(found - {22, 53, PORT} - llmnr - set(range(low, high + 1))))


def _holders(proc: Path, port: int) -> set[str]:
    """The binary holding each listener on port, "" where none is found."""
    sockets = {f"socket:[{row[9]}]": "" for row in _listeners_on(proc, port)}
    for fd in proc.glob("[0-9]*/fd/*"):
        try:
            link = os.readlink(fd)
        except OSError:
            continue
        if link in sockets:
            with suppress(OSError):
                sockets[link] = os.readlink(fd.parents[1] / "exe")
    return set(sockets.values())


def _config(text: str) -> dict:
    """The install's config here, or nothing where none can be read."""
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return {}


def held_writes(config: dict) -> bool | None:
    pool = config.get("pool")
    held = pool.get("writes_held") if isinstance(pool, dict) else None
    return held if isinstance(held, bool) else None


def chosen_mem(config: dict) -> int:
    """The figure `--pool-mem-mib` gave, which the installer records as `mem_mib`."""
    pool = config.get("pool")
    mib = pool.get("mem_mib") if isinstance(pool, dict) else 0
    return mib if isinstance(mib, int) and not isinstance(mib, bool) else 0


def in_apple_vm(root: Path = Path("/")) -> bool:
    dmi = root / "sys/class/dmi/id"
    found = (_text(dmi / "sys_vendor"), _text(dmi / "product_name"))
    return tuple(text.strip() for text in found) == APPLE_VM


def _mount_at_data(mountinfo: str) -> list[str]:
    mounts = [line.split(" - ") for line in mountinfo.splitlines()]
    here = [after.split() for before, after in mounts if before.split()[4] == DATA]
    return here[-1] if here else []


def limits_disks(mountinfo: str) -> bool:
    """`xfs_quota` takes only a mount point, so a folder on an XFS root is not one."""
    if not (found := _mount_at_data(mountinfo)):
        return False
    kind, _, options = found
    return kind == "xfs" and "prjquota" in options.split(",")


def _empty(folder: Path) -> bool:
    """Absent or empty, which is where the installer makes its disk pool."""
    try:
        return not folder.exists() or not any(folder.iterdir())
    except OSError:
        return False


def _others(listed: str, install_id: str) -> tuple[str, ...]:
    """Not this install's machines, proxies, helpers, and holders: a version's holder
    carries no install's label, and another install's machines are other work."""
    found = []
    for row in listed.splitlines():
        name, mine, helper, hold = (row.split("\t") + ["", "", ""])[:4]
        ours = install_id and install_id in (mine, helper)
        if name and not (ours or (hold and not mine)):
            found.append(name)
    return tuple(found)


def _denied(path: Path) -> bool:
    return path.exists() and not os.access(path, os.R_OK | os.W_OK)


def _closed(folder: Path) -> bool:
    return folder.exists() and not os.access(folder, os.R_OK | os.X_OK)


def _text(path: Path) -> str:
    try:
        return path.read_text(errors="replace")
    except OSError:
        return ""


def _mib(meminfo: str, field: str) -> int | None:
    found = re.search(rf"^{field}:\s+(\d+) kB$", meminfo, re.M)
    return int(found[1]) // 1024 if found else None


def _free_mib(path: Path) -> int:
    while not path.exists():
        path = path.parent
    return shutil.disk_usage(path).free // 2**20


def _pool_gib(root: Path) -> int:
    image = root / POOL_IMAGE.lstrip("/")
    if not (root / POOL_UNIT.lstrip("/")).exists() or not image.is_file():
        return 0
    return image.stat().st_size // 2**30


def _kvm_failed(device: Path) -> VmCheck | None:
    try:
        fd = os.open(device, os.O_RDWR)
    except OSError:
        return VmCheck.DEVICE
    try:
        return None if fcntl.ioctl(fd, GET_API_VERSION) == 12 else VmCheck.API_VERSION
    except OSError:
        return VmCheck.API_VERSION
    finally:
        os.close(fd)


def _distribution(os_release: str) -> str:
    fields = dict(re.findall(r"^(ID|VERSION_ID)=[\"']?([^\"'\n]*)", os_release, re.M))
    return f"{fields.get('ID', '')} {fields.get('VERSION_ID', '')}".strip()


def _connects(address: tuple[str, int]) -> bool:
    try:
        socket.create_connection(address, timeout=1).close()
    except OSError:
        return False
    return True


def _port_holder(proc: Path, port: int) -> str:
    if not _connects(("127.0.0.1", port)):
        return ""
    return HOSTBOXD if _answers_as_hostboxd(port) else _listener(proc, port)


def _answers_as_hostboxd(port: int) -> bool:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/healthz", headers={"Host": f"127.0.0.1:{PORT}"})
        response = connection.getresponse()
        answer = json.loads(response.read())
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()
    return (
        response.status == 200
        and isinstance(answer, dict)
        and answer.get("service") == HOSTBOXD
    )


LOOPBACK = (
    "0100007F",
    "00000000",
)  # 127.0.0.1 and any address, as /proc/net/tcp has them


def _uid_of(holder: str, rows: list[list[str]]) -> str:
    """The uid of the listener that answered on loopback: another address's
    listener on the same port is someone else's."""
    ours = [row[7] for row in rows if row[1].split(":")[0] in LOOPBACK]
    return ours[0] if holder == HOSTBOXD and len(set(ours)) == 1 else ""


def _listeners_on(proc: Path, port: int) -> list[list[str]]:
    rows = _text(proc / "net/tcp") + _text(proc / "net/tcp6")
    fields = [line.split() for line in rows.splitlines()]
    return [
        row
        for row in fields
        if len(row) > 9 and row[3] == LISTEN and row[1].endswith(f":{port:04X}")
    ]


def _listener(proc: Path, port: int) -> str:
    sockets = {f"socket:[{row[9]}]" for row in _listeners_on(proc, port)}
    for fd in proc.glob("[0-9]*/fd/*"):
        try:
            if os.readlink(fd) in sockets:
                process = fd.parents[1]
                return f"{_text(process / 'comm').strip()} (pid {process.name})"
        except OSError:
            continue
    return "an unknown process"


def _memory_users(proc: Path) -> tuple[tuple[str, int], ...]:
    pattern = re.compile(r"^Name:\s+(.+?)$.*^VmRSS:\s+(\d+) kB$", re.M | re.S)
    found = filter(None, map(pattern.search, map(_text, proc.glob("[0-9]*/status"))))
    users = [(match[1], int(match[2]) // 1024) for match in found]
    return tuple(sorted(users, key=lambda user: -user[1])[:5])
