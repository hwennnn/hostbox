"""Evaluate host prerequisites and explain capacity limits."""

import re
import stat
from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

from hostbox.domain.capabilities import DOCKER
from hostbox.host import dirty
from hostbox.host.box import SOCKET
from hostbox.host.plan import (
    DEFAULT_MACHINE_DISK_GIB,
    SIXTY_LINE,
    STEP_MIB,
    Pool,
    Refused,
    VirtualMachine,
    budget_in,
    free_for_pool,
    isolation,
    mem_budget,
    min_disk_free_gib,
    pick_runtime,
    pool_image_gib,
    pool_room_gib,
    size_pool,
)
from hostbox.host.probe import HOSTBOXD, METADATA, PORT, HostFacts
from hostbox.host.recall import cpu_set
from hostbox.host.uids import chosen, holders, reserved, span
from hostbox.host.units import FIREWALL_PATH, GUEST_SLICE
from hostbox.runtime.uid_claims import configured

ARCHITECTURES = ("x86_64", "aarch64")
CONTROLLERS = frozenset({"memory", "pids", "cpu", "cpuset", "io"})
# A release named by its major version, as "rocky 9", holds for every minor one.
SUPPORTED = (
    "ubuntu 24.04", "ubuntu 22.04", "debian 12", "debian 13", "amzn 2023", "rocky 9"
)  # fmt: skip
RHEL = frozenset({"rhel", "rocky", "almalinux", "ol", "centos"})
MANAGERS = {"debian": "apt-get", "ubuntu": "apt-get", "amzn": "dnf"} | {
    name: "dnf" for name in RHEL
}
ENGINE_PACKAGES = {"debian": "docker.io", "ubuntu": "docker.io", "amzn": "docker"}
ENGINE_FOR_EGRESS = 29
OLDEST_ENGINE = 25  # its Engine API, 1.44, is the version hostbox's client speaks
SPEAKS = (
    f"older than {OLDEST_ENGINE}, the oldest that speaks Engine API 1.44, "
    "which hostbox uses"
)
GUIDE = "https://docs.docker.com/engine/install/"
# A distribution whose own engine package is older, as a run on it found.
OLD_PACKAGES = {
    "debian 12": ("Debian 12's docker.io is Docker 20.10", f"{GUIDE}debian/"),
}
WAVED_WHEN_INSTALLED = frozenset({"Memory", "Disk"})


class Verdict(StrEnum):
    OK = "ok"
    NOTE = "note"
    WARN = "warn"
    STOP = "stop"


@dataclass(frozen=True)
class Finding:
    check: str
    verdict: Verdict
    said: str


@dataclass(frozen=True)
class PoolMemory:
    budget_mib: int
    held_mib: int | None
    may_take_mib: int
    room_mib: int
    short_mib: int


@dataclass(frozen=True)
class Report:
    findings: tuple[Finding, ...]
    ready: bool
    summary: str
    pool: Pool | None
    isolation: dict[str, object] | None
    pool_memory: PoolMemory | None = None


def fits_now(budget_mib: int, held_mib: int | None, f: HostFacts) -> PoolMemory:
    """What the pool may still take, its budget less what machines hold, against the
    budget the sizing rule gives now. Held unknown counts the whole budget. One step
    of the rule's rounding short still fits: what else an install starts, such as an
    engine it adds, takes memory the install's sample had."""
    _, room = mem_budget(
        f.mem_total_mib, f.mem_available_mib + f.own_mib, f.swap_used_mib,
        f.dedicated or bool(f.mem_choice),
    )  # fmt: skip
    room, may_take = max(room, 0), budget_mib - (held_mib or 0)
    short = may_take - room if may_take - room > STEP_MIB else 0
    return PoolMemory(budget_mib, held_mib, may_take, room, short)


def short_line(m: PoolMemory) -> str:
    if m.held_mib is None:
        took = (
            f"the pool's whole {m.budget_mib} MiB, "
            "as hostboxd did not say what machines hold"
        )
    else:
        took = f"the {m.may_take_mib} MiB the pool may still take"
    return (
        f"{m.room_mib} MiB is left after the headroom, under {took}; "
        "sudo hostbox host resize"
    )


def _must(passed: bool, found: str, needed: str) -> tuple[Verdict, str]:
    if passed:
        return Verdict.OK, found
    return Verdict.STOP, f"{found}; {needed}"


def _cgroup(f: HostFacts) -> tuple[Verdict, str]:
    missing = ", ".join(sorted(CONTROLLERS - f.cgroup_controllers))
    found = f"no {missing}" if missing else "memory, pids, cpu, cpuset, and io are on"
    return _must(not missing, found, "every limit is a cgroup v2 limit")


def _memory(f: HostFacts, now: PoolMemory | None) -> tuple[Verdict, str]:
    if f.mem_total_mib is None or f.mem_available_mib is None:
        return Verdict.STOP, "no MemTotal and MemAvailable in /proc/meminfo"
    if now and now.short_mib:
        found = f"{f.mem_available_mib} of {f.mem_total_mib} MiB available"
        return Verdict.WARN, f"{found}; {short_line(now)}"
    try:
        _sized(f, min_disk_free_gib(f.dedicated))
    except Refused as why:
        return Verdict.STOP, str(why)
    found = f"{f.mem_available_mib} of {f.mem_total_mib} MiB available"
    if f.swap_used_mib:
        return Verdict.NOTE, (
            f"{found}, and {f.swap_used_mib} of {f.swap_total_mib} MiB of swap in use, "
            "which the plan counts as taken"
        )
    return Verdict.OK, found


def _sized(f: HostFacts, disk_free_gib: int) -> Pool:
    """Memory guests use is out of `MemAvailable` but is the pool's own, so a resize
    with machines running gives what it gives with them stopped."""
    return size_pool(
        f.mem_total_mib, f.mem_available_mib, f.cpus, disk_free_gib,
        overhead_mib=DOCKER.overhead_mib, dedicated=f.dedicated,
        swap_used=f.swap_used_mib, room_gib=f.pool_choice, guests=f.guests_mib or 0,
        mem_mib=f.mem_choice, own=f.own_mib,
    )  # fmt: skip


def _kvm(f: HostFacts) -> tuple[Verdict, str]:
    if f.kvm_failed is None and f.apple_vm and f.runtime == "firecracker":
        return (
            Verdict.WARN,
            f"KVM works. This host runs Firecracker. {SIXTY_LINE}",
        )
    if f.kvm_failed is None and f.apple_vm:
        return Verdict.WARN, (
            f"KVM works. On Firecracker: {SIXTY_LINE} So Docker, unless you accept "
            "that with --runtime firecracker"
        )
    if f.kvm_failed is None:
        return Verdict.OK, "KVM works; the installer boots a test microVM"
    if f.kvm_denied:
        return Verdict.WARN, f"could not check: uid {f.uid} cannot open /dev/kvm"
    wall = pick_runtime(f.kvm_failed, False, f.virt)
    return Verdict.WARN, f"{wall.why_not}, so Docker. To get a VM: {wall.to_change}"


def family(f: HostFacts) -> str:
    return f.distribution.partition(" ")[0]


CONFINED = (
    "its engine runs confined, where it cannot open hostbox's release under "
    "/opt/hostbox or mount its pool at /var/lib/hostbox, so no machine could start"
)
REMOVE_SNAP = "remove it with sudo snap remove docker, then run this again"


def engine_refusal(f: HostFacts, installed: bool) -> str | None:
    """Why the Docker runtime cannot run on the engine here, or on the one the
    distribution would install. An engine installed but stopped is judged once it
    starts; a `docker` command alone is no engine."""
    if f.docker_snap and f.docker_version:
        return f"Docker's snap answers on {SOCKET}, and {CONFINED}: {REMOVE_SNAP}"
    if f.docker_snap:
        return (
            f"Docker's snap is installed and does not answer, and started, {CONFINED}; "
            f"another engine beside it would fight it for {SOCKET}: {REMOVE_SNAP}"
        )
    if f.docker_version:
        return version_refusal(f.docker_version)
    if installed:
        return None
    if family(f) in RHEL:
        return (
            f"{f.distribution} packages no Docker Engine, and none is installed: "
            f"install docker-ce from Docker's repository, as {GUIDE}rhel/ says, "
            "then run this again"
        )
    if f.distribution not in OLD_PACKAGES:
        return None
    package, guide = OLD_PACKAGES[f.distribution]
    return (
        f"{package}, {SPEAKS}: install docker-ce from Docker's apt repository, as "
        f"{guide} says, then run this again"
    )


def dockers_repository(f: HostFacts) -> str | None:
    """Which of Docker's repositories the installer installs the engine from: where
    none is installed and the distribution packages none new enough."""
    if f.docker_version or f.docker_engine or f.docker_snap:
        return None
    if family(f) in RHEL:
        return "rhel"
    return "debian" if f.distribution in OLD_PACKAGES else None


def version_refusal(version: str) -> str | None:
    """Why an engine that answered `docker version` with this cannot carry the
    Docker runtime: too old, or no version hostbox can read."""
    major = re.match(r"\d+", version)
    if major and int(major[0]) >= OLDEST_ENGINE:
        return None
    if major:
        return (
            f"Docker {version} is {SPEAKS}: upgrade it, as {GUIDE} says, "
            "then run this again"
        )
    if not version:
        return unjudged("`docker version` named no engine version")
    released = f"install a released Docker {OLDEST_ENGINE} or newer, as {GUIDE} says"
    return unjudged(f"`docker version` answered {version!r}, not a version", released)


def unjudged(why: str, do: str = "") -> str:
    do = do or "see `systemctl status docker` and `journalctl -u docker`"
    return f"Docker's engine cannot be judged, since {why}: {do}, then run this again"


def _docker(f: HostFacts) -> tuple[Verdict, str]:
    if not f.docker_version and f.docker_denied:
        said = f"could not check: uid {f.uid} cannot open the socket; try sudo"
        return Verdict.WARN, said
    if refused := engine_refusal(f, f.docker_engine or bool(dockers_repository(f))):
        return Verdict.WARN, f"the Docker runtime cannot run here: {refused}"
    if not f.docker_version and f.docker_engine:
        return Verdict.WARN, "no engine answers; the installer starts it and judges it"
    if not f.docker_version:
        return Verdict.WARN, "no engine answers; the installer installs one if needed"
    major = re.match(r"\d+", f.docker_version)
    if major and int(major[0]) >= ENGINE_FOR_EGRESS:
        return Verdict.OK, f"Engine {f.docker_version}"
    return Verdict.WARN, (
        f"Engine {f.docker_version} is below {ENGINE_FOR_EGRESS}: at 512 egress "
        "networks, attach took 648 ms against 124 ms"
    )


def _tailscale(f: HostFacts) -> tuple[Verdict, str]:
    if f.tailscale_running:
        return Verdict.OK, "Running"
    return Verdict.NOTE, "not running, so the connect line uses SSH"


def _port(f: HostFacts) -> tuple[Verdict, str]:
    address = f"127.0.0.1:{PORT}"
    if f.port_holder == HOSTBOXD:
        return Verdict.OK, f"an existing hostboxd holds {address}"
    if f.port_holder:
        return Verdict.STOP, f"{f.port_holder} holds {address}, and the port is fixed"
    return Verdict.OK, f"{address} is free"


def _existing(f: HostFacts) -> tuple[Verdict, str]:
    if f.install_id and f.hostboxd:
        return Verdict.WARN, f"install {f.install_id}; {f.hostboxd}"
    if f.install_id:
        said = f"install {f.install_id}; the installer repairs or upgrades it"
        return Verdict.NOTE, said
    if f.install_denied:
        return Verdict.WARN, f"could not check: uid {f.uid} cannot read /etc/hostbox"
    return Verdict.OK, "none"


def _metadata(f: HostFacts) -> tuple[Verdict, str]:
    address = ":".join(map(str, METADATA))
    if f.metadata_reachable:
        return Verdict.NOTE, f"{address} answers; see isolation attack 9"
    return Verdict.OK, f"{address} does not answer"


def _generated_name(name: str) -> bool:
    """Whether a part of the name, between dashes and underscores, looks random."""
    return any(
        len(part) >= 12
        and (
            re.fullmatch(r"[a-f0-9]+", part, re.I)
            or (re.search(r"[a-z]", part, re.I) and re.search(r"\d", part))
        )
        for part in re.split(r"[-_]", name)
    )


def workload_summary(f: HostFacts, *, brief: bool = True) -> str:
    users = f.memory_users
    if brief:
        counts = Counter(name for name, _ in users)
        totals = Counter()
        for name, mib in users:
            totals[name] += mib
        users = tuple(
            (f"{name} x{counts[name]}" if counts[name] > 1 else name, mib)
            for name, mib in totals.most_common()
        )
    largest = ", ".join(f"{name} {mib} MiB" for name, mib in users)
    parts = []
    if f.containers:
        containers = f"containers: {', '.join(f.containers)}"
        if brief:
            count = len(f.containers)
            names = sorted(
                f.containers, key=lambda name: (_generated_name(name), name)
            )[:5]
            head = f"{count} running container{'s' * (count != 1)}"
            while True:
                more = f" and {count - len(names)} more" if count > len(names) else ""
                containers = head + (f": {', '.join(names)}{more}" if names else "")
                # Leave room for the verdict and row title in doctor's table.
                if not names or len(containers) + len(largest) + 11 <= 170:
                    break
                names.pop()
        parts.append(containers)
    elif f.docker_denied:
        parts.append("containers: could not check")
    if largest:
        parts.append(f"largest: {largest}")
    return "; ".join(parts) if parts else "none found"


def _workloads(f: HostFacts) -> tuple[Verdict, str]:
    busy = f.containers or f.docker_denied or f.memory_users
    return Verdict.NOTE if busy else Verdict.OK, workload_summary(f)


def _room(f: HostFacts) -> int:
    """The free space hostbox's pool was sized from, which gives back its budget."""
    if f.pool_gib:
        return free_for_pool(f.pool_gib, f.dedicated)
    return f.disk_free_gib


def _disk(f: HostFacts) -> tuple[Verdict, str]:
    if not f.pool_gib:
        least, mib = min_disk_free_gib(f.dedicated), f.disk_free_mib
        if f.disk_free_gib >= least or mib is None:
            free = f"{f.disk_free_gib} GiB free for /var/lib/hostbox"
            return _must(f.disk_free_gib >= least, free, f"needs {least} GiB")
        # In tenths, the free space down and what is short up, so freeing it is enough.
        short = -(-(least * 1024 - mib) * 10 // 1024) / 10
        where = "on the filesystem that holds /var/lib/hostbox"
        return Verdict.STOP, (
            f"{mib * 10 // 1024 / 10:g} GiB free for /var/lib/hostbox; "
            f"needs {least} GiB: free {short:g} GiB more {where}"
        )
    pool, budget = f"hostbox's pool of {f.pool_gib} GiB", budget_in(f.pool_gib)
    if budget < DEFAULT_MACHINE_DISK_GIB:
        return Verdict.STOP, (
            f"{pool} holds {budget} GiB of disks; "
            f"a default machine's disk is {DEFAULT_MACHINE_DISK_GIB} GiB"
        )
    if not f.quota_mount:
        return Verdict.STOP, (
            f"{pool} is not mounted at /var/lib/hostbox, and hostboxd starts only "
            "on it; the installer mounts it"
        )
    found = f"{pool} holds {budget} GiB of disks, and {f.disk_free_gib} GiB is free"
    if f.disk_free_gib < DEFAULT_MACHINE_DISK_GIB:
        return Verdict.WARN, (
            f"{found}, under a default machine's disk of {DEFAULT_MACHINE_DISK_GIB} GiB"
        )
    return Verdict.OK, found


def pool_made(f: HostFacts) -> int:
    """The size of the pool's image an install would make here, or 0 for none."""
    if f.quota_mount or f.data_mounted or f.pool_gib or not f.data_empty:
        return 0
    budget = budget_in(pool_room_gib(f.disk_free_gib, f.dedicated))
    return f.pool_choice or pool_image_gib(budget) * bool(budget)


def _disk_limit(f: HostFacts) -> tuple[Verdict, str]:
    if f.quota_mount:
        return Verdict.OK, "/var/lib/hostbox is XFS with project quota"
    if image := pool_made(f):
        return Verdict.OK, (
            f"the installer makes a disk pool of {image} GiB at "
            f"/var/lib/hostbox-pool.img, of the {f.disk_free_gib} GiB free, and "
            f"limits each disk in it, {budget_in(image)} GiB for all of them"
        )
    return Verdict.NOTE, (
        "disks are not limited: /var/lib/hostbox is not an XFS mount with project quota"
    )


def _guest_uids(f: HostFacts) -> tuple[Verdict, str]:
    default = configured({})
    if (block := f.guest_uids) is None:
        found, said = chosen(f.passwd + f.group, f.subuid, f.subgid)
        if found is None:
            return Verdict.STOP, said
        return Verdict.OK if found == default else Verdict.NOTE, said
    if taken := holders(block, f.passwd + f.group, f.subuid, f.subgid):
        return Verdict.STOP, f"{span(block)} are for guests; {'; '.join(taken)}"
    said = f"{span(block)} are free; the installer reserves them"
    if reserved(block, f.subuid) and reserved(block, f.subgid):
        said = f"{span(block)} are reserved for hostbox"
    if block == default:
        return Verdict.OK, said
    taken = f"{span(default)} were taken"
    return Verdict.NOTE, f"{said}, as /etc/hostbox/config.toml records: {taken}"


def _groups(uid: str, passwd: str, group: str) -> set[str]:
    rows = [line.split(":") for line in passwd.splitlines()]
    user = next((row for row in rows if len(row) > 3 and row[2] == uid), None)
    if user is None:
        return set()
    rows = [line.split(":") for line in group.splitlines()]
    joined = {row[2] for row in rows if len(row) > 3 and user[0] in row[3].split(",")}
    return {user[3]} | joined


def _uid_claims(f: HostFacts) -> tuple[Verdict, str]:
    """A uid that cannot write the claims fails every create, as runtime.md says."""
    if f.claims is None:
        return Verdict.OK, "no /run/hostbox, so hostboxd claims no uid here"
    path, owner, gid, mode = f.claims
    uid = f.hostboxd_uid or ("0" if f.install_id else f.uid)
    who = f"hostboxd {'runs' if f.hostboxd_uid else 'would run'} as uid {uid}"
    if not stat.S_ISDIR(mode):
        return Verdict.WARN, f"{path} is not a folder, so {who} cannot claim a uid"
    shift = 0
    if uid == str(owner):
        shift = 6
    elif str(gid) in _groups(uid, f.passwd, f.group):
        shift = 3
    if uid == "0" or (mode >> shift) & 0o3 == 0o3:
        return Verdict.OK, f"{who} and can claim guest uids in {path}"
    return Verdict.WARN, (
        f"{path} is owned by uid {owner} with mode {stat.S_IMODE(mode):04o}, and "
        f"{who}, so it cannot claim a guest uid and every create fails: run "
        "hostboxd as root, as the installed service does"
    )


def _firewall(f: HostFacts) -> tuple[Verdict, str]:
    """A warning, not a stop: an install loads the table, so it must not be refused."""
    if not f.install_id:
        return Verdict.OK, "table inet hostbox: the installer loads it"
    if f.uid != "0":
        return Verdict.WARN, f"could not check: uid {f.uid} cannot list nftables"
    if not f.firewall_wanted:
        return Verdict.WARN, f"could not load {FIREWALL_PATH} in a network namespace"
    fix = (
        "hostboxd's journal says why it did not load it again, and sudo systemctl "
        "restart hostboxd loads it"
    )
    mend = f", so guests may reach this host's ports and 169.254.0.0/16: {fix}"
    if not f.firewall:
        return Verdict.WARN, f"table inet hostbox is not loaded{mend}"
    if f.firewall != f.firewall_wanted:
        return Verdict.WARN, f"table inet hostbox differs from {FIREWALL_PATH}{mend}"
    if f.nat_missing:
        said = f"table ip {f.nat_missing} is not loaded, so allowlist machines have "
        return Verdict.WARN, f"{said}no route out: {fix}"
    return Verdict.OK, f"table inet hostbox is loaded as {FIREWALL_PATH} has it"


def _slice(f: HostFacts) -> tuple[Verdict, str]:
    """Admission counts the config's budget, and the kernel enforces the slice's."""
    mib, cpus = f.slice_wanted
    if not f.install_id or not mib:
        return Verdict.OK, f"{GUEST_SLICE}: the installer writes it"
    memory, listed = f.slice_live
    pins = " ".join(f.slice_pins)
    fix = f"sudo rm {pins} && sudo systemctl daemon-reload, or " if pins else ""
    fix += "running the installer again, applies the config's"
    outrank = f"; {pins} outrank its unit until a reboot" if pins else ""
    if not memory:
        found = f"{GUEST_SLICE} is not running"
        if pins:
            return Verdict.WARN, f"{found}{outrank}: {fix}"
        return Verdict.OK, f"{found}; it starts with hostboxd"
    live = int(memory) >> 20 if memory.isdigit() else 0
    found = f"{live} MiB" if live else memory
    known = cpu_set(listed)
    listed = listed if known is not None else "that cannot be read"
    said = f"the running {GUEST_SLICE} enforces MemoryMax {found} and CPUs {listed}"
    if (live, known) == (mib, frozenset(range(cpus))) and not pins:
        return Verdict.OK, f"{said}, as the config has them"
    return Verdict.WARN, (
        f"{said}, and the config {mib} MiB and 0-{cpus - 1}, so admission counts one "
        f"limit and the kernel enforces another{outrank}: {fix}"
    )


def _dirty(f: HostFacts) -> tuple[Verdict, str]:
    """A warning, not a stop: another tool may own them."""
    holds, said = dirty.row(f.dirty_file, f.dirty, bool(f.install_id), f.dirty_held)
    return Verdict.OK if holds else Verdict.WARN, said


def _restarts(f: HostFacts) -> tuple[Verdict, str]:
    """OK only where Perl, reading the config as needrestart does, gave mode `l`."""
    if f.needrestart is None:
        return Verdict.OK, "no needrestart"
    if f.needrestart == "l":
        return Verdict.OK, "needrestart leaves hostboxd to the owner"
    named = {"": "at its default", "?": "with a config hostbox could not read"}.get(
        f.needrestart, f"in mode {f.needrestart}")
    return Verdict.NOTE, (
        f"needrestart, {named}, can restart hostboxd and the engine by itself when "
        "the system's packages are upgraded. To be asked first, put this line in "
        "/etc/needrestart/conf.d/hostbox.conf: $nrconf{restart} = 'l';"
    )


def supported(distribution: str) -> bool:
    return distribution in SUPPORTED or distribution.split(".")[0] in SUPPORTED


def _rows(f: HostFacts, now: PoolMemory | None) -> dict[str, tuple[Verdict, str]]:
    return {
        "Root": _must(f.uid == "0", f"uid {f.uid}", "run as root"),
        "Init system": _must(
            f.systemd, "systemd" if f.systemd else "no /run/systemd/system",
            "v1 supports systemd only",
        ),
        "cgroup v2": _cgroup(f),
        "Architecture": _must(
            f.arch in ARCHITECTURES, f.arch, "needs x86_64 or aarch64"
        ),
        "Distribution": _must(
            supported(f.distribution), f.distribution or "no /etc/os-release",
            "the installer stops unless --force",
        ),
        "Memory": _memory(f, now),
        "CPUs": (Verdict.OK, str(f.cpus)),
        "Disk": _disk(f),
        "Disk limit": _disk_limit(f),
        "KVM": _kvm(f),
        "Docker": _docker(f),
        "Tailscale": _tailscale(f),
        "Port": _port(f),
        "Existing install": _existing(f),
        "Metadata service": _metadata(f),
        "Other workloads": _workloads(f),
        "Guest uids": _guest_uids(f),
        "Uid claims": _uid_claims(f),
        "Firewall": _firewall(f),
        "Slice": _slice(f),
        "Dirty limits": _dirty(f),
        "Service restarts": _restarts(f),
    }  # fmt: skip


def _summary(f: HostFacts, stops: int) -> str:
    if f.system != "Linux":
        return (
            f"{f.system} is not a host: a host is Linux with systemd and cgroup v2. "
            "hostbox up still runs here."
        )
    if f.uid != "0":
        return "Not root, so this cannot read all it needs: run it with sudo."
    if stops:
        return f"Checks that stop an install: {stops}."
    if f.install_id:
        return f"hostbox is installed here: install {f.install_id}."
    return "Ready to install."


def _pool(f: HostFacts) -> Pool | None:
    if f.mem_total_mib is None or f.mem_available_mib is None:
        return None
    try:
        return _sized(f, _room(f))
    except Refused:
        return None


def _isolation(f: HostFacts) -> dict[str, object] | None:
    if f.system != "Linux" or f.kvm_denied:
        return None
    if f.kvm_failed is None and not f.apple_vm:
        return None
    if f.apple_vm and f.kvm_failed is None and f.runtime == "firecracker":
        return isolation(VirtualMachine(), f.virt != "none", apple_vm=True)
    wall = pick_runtime(f.kvm_failed, False, f.virt, apple_vm=f.apple_vm)
    limited = f.quota_mount or bool(pool_made(f))
    nested = f.virt != "none" or f.apple_vm  # systemd 249 does not know Apple's
    return isolation(wall, nested, disk_limit=limited)


def report(
    f: HostFacts, *, brief: bool = True, now: PoolMemory | None = None
) -> Report:
    rows = _rows(f, now)
    if not brief:
        verdict, _ = rows["Other workloads"]
        rows["Other workloads"] = verdict, workload_summary(f, brief=False)
    findings = tuple(Finding(name, *row) for name, row in rows.items())
    waved = WAVED_WHEN_INSTALLED if f.install_id else frozenset()
    stops = sum(
        finding.verdict is Verdict.STOP and finding.check not in waved
        for finding in findings
    )
    return Report(
        findings=findings,
        ready=not stops,
        summary=_summary(f, stops),
        pool=_pool(f),
        isolation=_isolation(f),
        pool_memory=now,
    )
