from dataclasses import dataclass
from enum import StrEnum

DEFAULT_MACHINE_MEM_MIB = 512
CPU_SHARE = 8
DISK_LEFT_FREE_GIB = 10
POOL_RESERVE_GIB = 2
DEFAULT_MACHINE_DISK_GIB = 5


def pool_image_gib(disk_budget_gib: int) -> int:
    """The budget, hostbox's own data, and the 2 percent XFS keeps for itself."""
    return disk_budget_gib + POOL_RESERVE_GIB + -(-disk_budget_gib // 32)


def budget_in(room_gib: int) -> int:
    budget = max(room_gib - POOL_RESERVE_GIB, 0) * 32 // 33
    while budget and pool_image_gib(budget) > room_gib:
        budget -= 1
    return budget


MIN_DISK_FREE_GIB = DISK_LEFT_FREE_GIB + pool_image_gib(DEFAULT_MACHINE_DISK_GIB)

VM_STATEMENT = """\
Isolation: virtual machine.
Each machine runs its own Linux kernel under KVM. Code that takes over a
machine's kernel is still inside that virtual machine. To reach this host
or another machine it needs a bug in KVM or in Firecracker."""

NESTED_LINE = "This host is a virtual machine. Guests run nested: same wall, slower."
APPLE_WHY = "Apple's hypervisor stops this virtual machine at its 60th microVM"
APPLE_FIX = (
    "use a Linux host with KVM, a VPS or a server, since no setting on the Mac "
    "changes it"
)
SIXTY_LINE = (
    "This host stops every machine at its 60th microVM start since the virtual "
    "machine's boot."
)

SHARED_KERNEL_STATEMENT = """\
Isolation: shared kernel.
Every machine shares this host's Linux kernel with the other machines and
with everything else on this host. {limits}
A kernel bug that a guest can reach gives it this host.
Run only code you would run on this host as an unprivileged user.
Why not a virtual machine: {why_not}.
To get one: {to_change}, then run the installer again."""


LIMITS = {
    True: "Limits on memory, CPU, processes, and\ndisk hold.",
    False: (
        "Limits on memory, CPU, and processes\n"
        "hold. A disk's size is a target and not a limit: a machine can write\n"
        "past it and fill the filesystem its disk is on."
    ),
}


class VmCheck(StrEnum):
    DEVICE = "/dev/kvm does not open for reading and writing"
    API_VERSION = "the KVM_GET_API_VERSION ioctl does not answer 12"
    TEST_VM = "a test microVM did not answer one exec within 10 seconds"


FIXES = {
    VmCheck.DEVICE: "turn on virtualization, or nested virtualization, for this host",
    VmCheck.API_VERSION: "use a host kernel with a working KVM",
    VmCheck.TEST_VM: "move to a host whose provider lets KVM run a guest",
}
EC2_FIX = (
    "launch a C8i, M8i, or R8i instance with --cpu-options NestedVirtualization=enabled"
)


class Refused(Exception):
    pass


@dataclass(frozen=True)
class VirtualMachine:
    kind = "firecracker"
    boundary = "vm"


@dataclass(frozen=True)
class SharedKernel:
    why_not: str
    to_change: str
    kind = "docker"
    boundary = "shared_kernel"


@dataclass(frozen=True)
class Pool:
    headroom_mib: int
    mem_budget_mib: int
    slice_memory_max_mib: int
    vcpu_budget: int
    slice_cpus: int
    max_instances: int
    disk_budget_gib: int
    max_machine_mem_mib: int


def pick_runtime(
    kvm_failed: VmCheck | None,
    test_vm_booted: bool,
    virt: str = "none",
    override: str | None = None,
    require_vm: bool = False,
    apple_vm: bool = False,
) -> VirtualMachine | SharedKernel:
    failed = kvm_failed or (None if test_vm_booted else VmCheck.TEST_VM)
    if override == "docker":
        wall = SharedKernel("--runtime docker was given", "leave out --runtime docker")
    elif apple_vm and not kvm_failed and override != "firecracker":
        wall = SharedKernel(APPLE_WHY, APPLE_FIX)
    elif failed is None:
        wall = VirtualMachine()
    else:
        fix = EC2_FIX if virt == "amazon" else FIXES[failed]
        wall = SharedKernel(failed.value, fix)
    if isinstance(wall, SharedKernel) and (require_vm or override == "firecracker"):
        raise Refused(f"{wall.why_not}. To get a VM: {wall.to_change}.")
    return wall


def _slice_mib(budget: int) -> int:
    return budget * 11 // 10


def size_pool(
    mem_total: int,
    mem_available: int,
    cpus: int,
    disk_free: int,
    *,
    overhead_mib: int,
    cpu_share: int = CPU_SHARE,
) -> Pool:
    headroom = max(1024, mem_total // 5)
    budget = (mem_available - headroom) // 256 * 256
    reservation = DEFAULT_MACHINE_MEM_MIB + overhead_mib
    if budget < reservation:
        raise Refused(
            f"MemAvailable {mem_available} MiB minus headroom {headroom} MiB leaves a "
            f"pool of {max(budget, 0)} MiB, and one default machine reserves "
            f"{reservation} MiB."
        )
    if disk_free < MIN_DISK_FREE_GIB:
        raise Refused(
            f"{disk_free} GiB free for /var/lib/hostbox, under {MIN_DISK_FREE_GIB} GiB."
        )
    slice_cpus = max(cpus - 1, 1)
    vcpu_budget = slice_cpus * cpu_share
    disk_budget = budget_in(min(disk_free // 2, disk_free - DISK_LEFT_FREE_GIB))
    return Pool(
        headroom_mib=headroom,
        mem_budget_mib=budget,
        slice_memory_max_mib=_slice_mib(budget),
        vcpu_budget=vcpu_budget,
        slice_cpus=slice_cpus,
        max_instances=min(
            budget // reservation,
            vcpu_budget,
            disk_budget // DEFAULT_MACHINE_DISK_GIB,
            64,
        ),
        disk_budget_gib=disk_budget,
        max_machine_mem_mib=min(budget, 8192),
    )


def pool_line(pool: Pool) -> str:
    return (
        f"{pool.max_instances} machines at once, {pool.mem_budget_mib} MiB of memory, "
        f"{pool.vcpu_budget} vCPUs shared on {pool.slice_cpus} CPUs, "
        f"{pool.disk_budget_gib} GiB for all disks and snapshots"
    )


def saved_pool(pool: dict, limits: dict) -> Pool:
    budget, vcpus = pool["mem_budget_mib"], pool["vcpu_budget"]
    return Pool(
        headroom_mib=0,
        mem_budget_mib=budget,
        slice_memory_max_mib=_slice_mib(budget),
        vcpu_budget=vcpus,
        slice_cpus=max(vcpus // CPU_SHARE, 1),
        max_instances=pool["max_instances"],
        disk_budget_gib=limits["disk_budget_gib"],
        max_machine_mem_mib=limits["max_machine_mem_mib"],
    )


def isolation_statement(
    wall: VirtualMachine | SharedKernel,
    nested: bool,
    disk_limit: bool = False,
    apple_vm: bool = False,
) -> str:
    if isinstance(wall, SharedKernel):
        limits = LIMITS[disk_limit]
        return SHARED_KERNEL_STATEMENT.format(limits=limits, **vars(wall))
    lines = [VM_STATEMENT]
    if nested:
        lines.append(NESTED_LINE)
    if apple_vm:
        lines.append(SIXTY_LINE)
    return "\n".join(lines)


def isolation(
    wall: VirtualMachine | SharedKernel,
    nested: bool,
    disk_limit: bool = False,
    apple_vm: bool = False,
) -> dict[str, object]:
    return {
        "boundary": wall.boundary,
        "nested": nested,
        "statement": isolation_statement(wall, nested, disk_limit, apple_vm),
    }
