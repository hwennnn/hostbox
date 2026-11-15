import re
from dataclasses import dataclass
from enum import StrEnum

from hostbox.host.plan import (
    DEFAULT_MACHINE_DISK_GIB,
    DISK_LEFT_FREE_GIB,
    MIN_DISK_FREE_GIB,
    SIXTY_LINE,
    Pool,
    Refused,
    VirtualMachine,
    budget_in,
    isolation,
    pick_runtime,
    pool_image_gib,
    size_pool,
)
from hostbox.host.probe import HOSTBOXD, METADATA, PORT, HostFacts
from hostbox.host.uids import LAST, overlaps, reserved
from hostbox.runtime.uid_claims import UID_FLOOR

ARCHITECTURES = ("x86_64", "aarch64")
CONTROLLERS = frozenset({"memory", "pids", "cpu", "cpuset", "io"})
SUPPORTED = ("ubuntu 24.04", "ubuntu 22.04", "debian 12", "debian 13", "amzn 2023")
ENGINE_FOR_EGRESS = 29
DOCKER_OVERHEAD_MIB = 0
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
class Report:
    findings: tuple[Finding, ...]
    ready: bool
    summary: str
    pool: Pool | None
    isolation: dict[str, object] | None


def _must(passed: bool, found: str, needed: str) -> tuple[Verdict, str]:
    if passed:
        return Verdict.OK, found
    return Verdict.STOP, f"{found}; {needed}"


def _cgroup(f: HostFacts) -> tuple[Verdict, str]:
    missing = ", ".join(sorted(CONTROLLERS - f.cgroup_controllers))
    found = f"no {missing}" if missing else "memory, pids, cpu, cpuset, and io are on"
    return _must(not missing, found, "every limit is a cgroup v2 limit")


def _memory(f: HostFacts) -> tuple[Verdict, str]:
    if f.mem_total_mib is None or f.mem_available_mib is None:
        return Verdict.STOP, "no MemTotal and MemAvailable in /proc/meminfo"
    try:
        _sized(f, MIN_DISK_FREE_GIB)
    except Refused as why:
        return Verdict.STOP, str(why)
    return Verdict.OK, f"{f.mem_available_mib} of {f.mem_total_mib} MiB available"


def _sized(f: HostFacts, disk_free_gib: int) -> Pool:
    return size_pool(
        f.mem_total_mib, f.mem_available_mib, f.cpus, disk_free_gib,
        overhead_mib=DOCKER_OVERHEAD_MIB,
    )  # fmt: skip


def _kvm(f: HostFacts) -> tuple[Verdict, str]:
    if f.kvm_failed is None and f.apple_vm and f.runtime == "firecracker":
        return (
            Verdict.WARN,
            f"/dev/kvm answers 12. This host runs Firecracker. {SIXTY_LINE}",
        )
    if f.kvm_failed is None and f.apple_vm:
        return Verdict.WARN, (
            f"/dev/kvm answers 12. On Firecracker: {SIXTY_LINE} So Docker, "
            "unless --runtime firecracker"
        )
    if f.kvm_failed is None:
        return Verdict.OK, "/dev/kvm answers 12; the installer boots a test microVM"
    if f.kvm_denied:
        return Verdict.WARN, f"could not check: uid {f.uid} cannot open /dev/kvm"
    wall = pick_runtime(f.kvm_failed, False, f.virt)
    return Verdict.WARN, f"{wall.why_not}, so Docker. To get a VM: {wall.to_change}"


def _docker(f: HostFacts) -> tuple[Verdict, str]:
    if not f.docker_version and f.docker_denied:
        said = f"could not check: uid {f.uid} cannot open the socket; try sudo"
        return Verdict.WARN, said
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


def _workloads(f: HostFacts) -> tuple[Verdict, str]:
    users = ", ".join(f"{name} {mib} MiB" for name, mib in f.memory_users)
    parts = []
    if f.containers:
        parts.append(f"containers: {', '.join(f.containers)}")
    elif f.docker_denied:
        parts.append("containers: could not check")
    if users:
        parts.append(f"largest: {users}")
    return (Verdict.NOTE, "; ".join(parts)) if parts else (Verdict.OK, "none found")


def _room(f: HostFacts) -> int:
    """The free space hostbox's pool was sized from, which gives back its budget."""
    if f.pool_gib:
        return max(2 * f.pool_gib, f.pool_gib + DISK_LEFT_FREE_GIB)
    return f.disk_free_gib


def _disk(f: HostFacts) -> tuple[Verdict, str]:
    if not f.pool_gib:
        return _must(
            f.disk_free_gib >= MIN_DISK_FREE_GIB,
            f"{f.disk_free_gib} GiB free for /var/lib/hostbox",
            f"needs {MIN_DISK_FREE_GIB} GiB",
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


def _pool_made(f: HostFacts) -> int:
    """The disk budget of the pool an install would make here, or 0 for none."""
    if f.quota_mount or f.data_mounted or f.pool_gib or not f.data_empty:
        return 0
    return budget_in(min(f.disk_free_gib // 2, f.disk_free_gib - DISK_LEFT_FREE_GIB))


def _disk_limit(f: HostFacts) -> tuple[Verdict, str]:
    if f.quota_mount:
        return Verdict.OK, "/var/lib/hostbox is XFS with project quota"
    if budget := _pool_made(f):
        return Verdict.OK, (
            f"the installer makes a disk pool of {pool_image_gib(budget)} GiB at "
            f"/var/lib/hostbox-pool.img, of the {f.disk_free_gib} GiB free, and "
            f"limits each disk in it, {budget} GiB for all of them"
        )
    return Verdict.NOTE, (
        "disks are not limited: /var/lib/hostbox is not an XFS mount with project quota"
    )


def _guest_uids(f: HostFacts) -> tuple[Verdict, str]:
    span = f"{UID_FLOOR} to {LAST}"
    if taken := overlaps(f.passwd, f.subuid, f.subgid):
        return Verdict.STOP, f"{span} are for guests; {'; '.join(taken)}"
    if reserved(f.subuid) and reserved(f.subgid):
        return Verdict.OK, f"{span} are reserved for hostbox"
    return Verdict.OK, f"{span} are free; the installer reserves them"


def _rows(f: HostFacts) -> dict[str, tuple[Verdict, str]]:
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
            f.distribution in SUPPORTED, f.distribution or "no /etc/os-release",
            "the installer stops unless --force",
        ),
        "Memory": _memory(f),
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


def _pool(f: HostFacts, rows: dict[str, tuple[Verdict, str]]) -> Pool | None:
    if rows["Memory"][0] is Verdict.STOP or _room(f) < MIN_DISK_FREE_GIB:
        return None
    return _sized(f, _room(f))


def _isolation(f: HostFacts) -> dict[str, object] | None:
    if f.system != "Linux" or f.kvm_denied:
        return None
    if f.kvm_failed is None and not f.apple_vm:
        return None
    if f.apple_vm and f.kvm_failed is None and f.runtime == "firecracker":
        return isolation(VirtualMachine(), f.virt != "none", apple_vm=True)
    wall = pick_runtime(f.kvm_failed, False, f.virt, apple_vm=f.apple_vm)
    limited = f.quota_mount or bool(_pool_made(f))
    return isolation(wall, f.virt != "none", disk_limit=limited)


def report(f: HostFacts) -> Report:
    rows = _rows(f)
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
        pool=_pool(f, rows),
        isolation=_isolation(f),
    )
