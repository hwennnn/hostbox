"""Choose a runtime and size its pool from measured host resources."""

from dataclasses import dataclass, replace
from enum import StrEnum

from hostbox.domain.capabilities import DOCKER

DEFAULT_MACHINE_MEM_MIB = 512
SLOT_MIB = DEFAULT_MACHINE_MEM_MIB + DOCKER.overhead_mib
CPU_SHARE = 8
STEP_MIB = 256  # the memory budget's rounding
DISK_LEFT_FREE_GIB = 10
POOL_RESERVE_GIB = 2
DEDICATED_RESERVE_GIB = 7
DEFAULT_MACHINE_DISK_GIB = 5


def pool_image_gib(disk_budget_gib: int) -> int:
    """The budget, hostbox's own data, and the 2 percent XFS keeps for itself."""
    return disk_budget_gib + POOL_RESERVE_GIB + -(-disk_budget_gib // 32)


def budget_in(room_gib: int) -> int:
    budget = max(room_gib - POOL_RESERVE_GIB, 0) * 32 // 33
    while budget and pool_image_gib(budget) > room_gib:
        budget -= 1
    return budget


def min_disk_free_gib(dedicated: bool = False) -> int:
    left = DEDICATED_RESERVE_GIB if dedicated else DISK_LEFT_FREE_GIB
    return left + pool_image_gib(DEFAULT_MACHINE_DISK_GIB)


def pool_room_gib(disk_free: int, dedicated: bool = False) -> int:
    if dedicated:
        return disk_free - DEDICATED_RESERVE_GIB
    return min(disk_free // 2, disk_free - DISK_LEFT_FREE_GIB)


def free_for_pool(pool_gib: int, dedicated: bool = False) -> int:
    """The free space a pool of this size was made from, which gives back its room."""
    if dedicated:
        return pool_gib + DEDICATED_RESERVE_GIB
    return max(2 * pool_gib, pool_gib + DISK_LEFT_FREE_GIB)


MIN_DISK_FREE_GIB = min_disk_free_gib()

VM_STATEMENT = """\
Isolation: virtual machine.
Each machine runs its own Linux kernel under KVM. Code that takes over a
machine's kernel is still inside that virtual machine. To reach this host
or another machine it needs a bug in KVM or in Firecracker."""

NESTED_LINE = "This host is a virtual machine. Guests run nested: same wall, slower."
APPLE_WHY = "Apple's hypervisor stops this virtual machine at its 60th microVM"
APPLE_FIX = (
    "use a Linux host with KVM, a VPS or a server, or accept that limit with "
    "--runtime firecracker"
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
    dedicated: bool = False
    mem_chosen: bool = False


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


def budget_of(slice_mib: int) -> int:
    """The budget a slice's `MemoryMax` was written from, or 0 for none."""
    budget = -(-slice_mib * 10 // 11)
    return budget if _slice_mib(budget) == slice_mib else 0


def held_pool(pool: Pool, budget: int, saved: bool) -> Pool:
    """The budget a slice holds, with a fresh pool's other limits sized to it."""
    held = replace(pool, mem_budget_mib=budget, slice_memory_max_mib=_slice_mib(budget))
    most = min(budget // SLOT_MIB, pool.vcpu_budget, 64)
    return held if saved else replace(
        held, max_instances=most, max_machine_mem_mib=min(budget, 8192)
    )


def mem_budget(
    mem_total: int, mem_available: int, swap_used: int = 0, dedicated: bool = False
) -> tuple[int, int]:
    """The headroom, and the memory budget the sizing rule gives from these."""
    headroom = 1024 if dedicated else max(1024, mem_total // 5)
    return headroom, (mem_available - swap_used - headroom) // STEP_MIB * STEP_MIB


def size_pool(
    mem_total: int,
    mem_available: int,
    cpus: int,
    disk_free: int,
    *,
    overhead_mib: int,
    cpu_share: int = CPU_SHARE,
    dedicated: bool = False,
    swap_used: int = 0,
    room_gib: int = 0,
    guests: int = 0,
    mem_mib: int = 0,
    own: int = 0,
) -> Pool:
    """Pages swapped out belong to programs that read them back, so swap in use is
    memory taken, which `MemAvailable` does not count. What guests use is out of
    `MemAvailable` too, and is the pool's own. A figure the owner chose keeps the
    1024 MiB a dedicated host keeps. What hostbox's own services hold is the host's
    base, as before they started."""
    available = mem_available + guests + own
    headroom, budget = mem_budget(
        mem_total, available, swap_used, dedicated or bool(mem_mib)
    )
    reservation = DEFAULT_MACHINE_MEM_MIB + overhead_mib
    if mem_mib and not reservation <= mem_mib <= budget:
        fits = (
            f"give --pool-mem-mib {reservation} to {budget}" if budget >= reservation
            else f"free {reservation - budget} MiB for one default machine first"
        )  # fmt: skip
        raise Refused(
            f"{mem_mib} MiB for machines, from --pool-mem-mib, is "
            + (f"under one default machine's {reservation} MiB" if mem_mib < reservation
               else f"more than the {max(budget, 0)} MiB that MemAvailable less swap "
               f"in use less {headroom} MiB for the host leaves")
            + f": {fits}"
        )  # fmt: skip
    budget = mem_mib or budget
    if budget < reservation:
        used = f" plus {guests} MiB that machines use" if guests else ""
        used += f" plus {own} MiB that hostbox's services hold" if own else ""
        swap = f" minus {swap_used} MiB of swap in use and" if swap_used else " minus"
        raise Refused(
            f"MemAvailable {mem_available} MiB{used}{swap} headroom {headroom} MiB "
            f"leaves a pool of {max(budget, 0)} MiB, and one default machine reserves "
            f"{reservation} MiB."
        )
    if disk_free < (least := min_disk_free_gib(dedicated)):
        raise Refused(f"{disk_free} GiB free for /var/lib/hostbox, under {least} GiB.")
    slice_cpus = max(cpus - 1, 1)
    vcpu_budget = slice_cpus * cpu_share
    disk_budget = budget_in(room_gib or pool_room_gib(disk_free, dedicated))
    return Pool(
        headroom_mib=headroom,
        mem_budget_mib=budget,
        slice_memory_max_mib=_slice_mib(budget),
        vcpu_budget=vcpu_budget,
        slice_cpus=slice_cpus,
        max_instances=min(
            budget // reservation,
            vcpu_budget,
            64,
        ),
        disk_budget_gib=disk_budget,
        max_machine_mem_mib=min(budget, 8192),
        dedicated=dedicated,
        mem_chosen=bool(mem_mib),
    )


def pool_line(pool: Pool) -> str:
    machines = f"{pool.max_instances} machine{'s' * (pool.max_instances != 1)}"
    cpus = f"{pool.slice_cpus} CPU{'s' * (pool.slice_cpus != 1)}"
    shared = "" if pool.dedicated else " shared with the host"
    chosen = ", set by --pool-mem-mib" * pool.mem_chosen
    return (
        f"up to {machines} at once, {pool.mem_budget_mib} MiB of memory{chosen}, "
        f"a cap of {pool.vcpu_budget} vCPUs on {cpus}{shared}, "
        f"{pool.disk_budget_gib} GiB for all disks and snapshots"
    )


def pool_description(pool: Pool, limited: bool, fresh: Pool | None = None) -> str:
    disks = pool.disk_budget_gib // DEFAULT_MACHINE_DISK_GIB
    if not limited:
        advice = "The budget counts what disks and snapshots really hold"
    else:
        advice = f"Disk budget holds {disks} default 5 GiB disk{'s' * (disks != 1)}; "
        if disks < pool.max_instances:
            room = pool_image_gib((disks + 1) * DEFAULT_MACHINE_DISK_GIB)
            advice += f"{disks + 1} default machines need a pool of at least {room} GiB"
        else:
            limits = {
                "memory": pool.mem_budget_mib // SLOT_MIB,
                "vCPUs": pool.vcpu_budget,
                "cap of 64": 64,
            }
            why = " and ".join(k for k, v in limits.items() if v <= pool.max_instances)
            why = why or f"saved cap of {pool.max_instances}"
            advice += (
                f"concurrency is limited by {why}; "
                "a bigger pool gives no more machines"
            )
    if fresh and pool.max_instances < fresh.max_instances:
        advice += (
            "; sudo hostbox host resize "
            f"would give up to {fresh.max_instances} machines at once"
        )
    return f"{pool_line(pool)}.\n{advice}"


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
        dedicated=pool.get("dedicated", False),
        mem_chosen="mem_mib" in pool,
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
    if nested or apple_vm:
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
        "nested": nested or apple_vm,
        "statement": isolation_statement(wall, nested, disk_limit, apple_vm),
    }
