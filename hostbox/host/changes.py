"""Describe the effects of a proposed install on existing workloads."""

from hostbox.host import dirty, docker_ce
from hostbox.host.box import Box
from hostbox.host.checks import pool_made, workload_summary
from hostbox.host.plan import Pool, mem_budget
from hostbox.host.probe import HostFacts
from hostbox.host.uids import reserved, span
from hostbox.host.units import DIRTY_BACKGROUND_BYTES, DIRTY_BYTES
from hostbox.runtime.uid_claims import UidBlock

KEEPS = "which keeps machines from this host and 169.254.0.0/16"


def joined(words: list[str]) -> str:
    head = ", ".join(words[:-1]) + ("," if len(words) > 2 else "")
    return f"{head} and {words[-1]}" if head else "".join(words)


def others(f: HostFacts) -> list[str]:
    """What says that this host runs other work: the rule in hosts.md."""
    count = len(f.containers)
    containers = [f"{count} running container{'s' * (count > 1)}"] * bool(count)
    return containers + _services(f)


def _services(f: HostFacts) -> list[str]:
    ports = [str(port) for port in f.listening[:8]]
    ports += [f"{len(f.listening) - 8} more"] * (len(f.listening) > 8)
    return [
        *[f"services listening on ports {joined(ports)}"] * bool(ports),
        *[f"{f.swap_used_mib} MiB of swap in use"] * bool(f.swap_used_mib),
    ]


def before(f: HostFacts, which: int) -> str:
    share = f"{f.dirty[which + 2]} percent of available memory"
    return f"{f.dirty[which] // 2**20} MiB" if f.dirty[which] else share


def _figure(f: HostFacts, pool: Pool) -> str:
    """How the memory figure was chosen: by the owner, or by the rule in hosts.md."""
    if pool.mem_chosen:
        given = f", as --pool-mem-mib gave, of the {f.mem_available_mib} MiB available."
        return f"{given} {taken_from_others(f, pool)}".rstrip()
    swap = f" less {f.swap_used_mib} MiB of swap in use" * bool(f.swap_used_mib)
    return (
        f": the {f.mem_available_mib} MiB available now{swap} less a headroom of "
        f"{pool.headroom_mib} MiB, the larger of 1024 MiB and a fifth of the "
        f"{f.mem_total_mib} MiB here, rounded down to 256; --pool-mem-mib sets it."
    )


def taken_from_others(f: HostFacts, pool: Pool) -> str:
    """What a chosen figure takes from the headroom the rule keeps for other work."""
    if not pool.mem_chosen or f.dedicated:
        return ""
    available = f.mem_available_mib + (f.guests_mib or 0)
    headroom, rule = mem_budget(f.mem_total_mib, available, f.swap_used_mib)
    said = (
        f"The figure is held to a headroom of 1024 MiB, not the {headroom} MiB the "
        "rule keeps for other work here"
    )
    if (over := pool.mem_budget_mib - rule) > 0:
        said += (
            f"; {pool.mem_budget_mib} MiB is {over} MiB above the rule's {rule} MiB, "
            f"so the host's other work has {over} MiB less than the rule leaves it"
        )
    return f"{said}."


def listed(
    box: Box, f: HostFacts, pool: Pool, vm: bool, wanted: list[str], block: UidBlock,
    repo: str | None = None,
) -> list[str]:  # fmt: skip
    """Each change this install makes for the whole host, with its number."""
    made, lines = pool_made(f), []
    if wanted:
        lines.append(f"Installs {joined(wanted)} from the distribution's packages.")
    if repo:
        lines.append(docker_ce.listed(repo))
    units = ["hostboxd", "hostbox.slice", *["hostbox-pool.service"] * bool(made)]
    user = "" if box.asks("getent", "passwd", "hostbox") else "the user hostbox, and "
    lines.append(f"Adds {user}the services {joined(units)}, which start at every boot.")
    lines.append(
        f"Takes {made} GiB of the {f.disk_free_gib} GiB free for a disk pool, "
        "/var/lib/hostbox-pool.img mounted at /var/lib/hostbox, for machines' disks: "
        f"{f.disk_free_gib - made} GiB stays free for everything else."
        if made
        else f"Lets machines' disks in /var/lib/hostbox take up to "
        f"{pool.disk_budget_gib} GiB of the {f.disk_free_gib} GiB free there."
    )
    lines.append(
        f"Lets machines use up to {pool.mem_budget_mib} MiB of memory, "
        f"{pool.slice_memory_max_mib} MiB with what runs them{_figure(f, pool)}"
    )
    lines.append(f"Lets them use {pool.slice_cpus} of the {f.cpus} CPUs, shared.")
    lines.append(
        "Sets those two limits on hostbox.slice from its unit alone: a MemoryMax or "
        "AllowedCPUs put on it with systemctl set-property is removed."
    )
    if f.swap_used_mib:
        lines.append(
            f"{f.swap_used_mib} of {f.swap_total_mib} MiB of swap is in use, and the "
            "memory above counts it as taken, since what is swapped out is read back. "
            "Machines never use swap."
        )
    if f.dirty_limits and f.dirty[:2] != (DIRTY_BYTES, DIRTY_BACKGROUND_BYTES):
        lines.append(
            "Sets how much written data every program here may keep in memory "
            f"before it goes to disk: vm.dirty_bytes from {before(f, 0)} to 64 MiB, "
            f"and vm.dirty_background_bytes from {before(f, 1)} to 16 MiB. A database "
            "measured under write load beside hostbox ran 14 to 33 percent fewer "
            "transactions with them, at 1.5 to 1.6 times the p99 latency; "
            "--no-dirty-limits leaves them as they are."
        )
    if f.dirty_limits is False and not dirty.paired(f.dirty):
        lines.append(
            "Leaves vm.dirty_bytes and vm.dirty_background_bytes as they are, since "
            "setting them low slows a database here. On some kernels a machine's "
            "buffered write larger than its memory then gets its writer killed; "
            "--dirty-limits sets them."
        )
    if f.dirty_held is None and not dirty.paired(f.dirty):
        lines.append(dirty.measuring(f.dirty_limits is None))
    if not (reserved(block, f.subuid) and reserved(block, f.subgid)):
        lines.append(
            f"Reserves uids and gids {span(block)} for machines in /etc/subuid and "
            "/etc/subgid; no account's range moves."
        )
    lines.append(
        f"Adds the nftables tables hostbox, {KEEPS}, and hostbox-egress, which sends "
        "their traffic out through this host."
        if vm
        else f"Adds the nftables table hostbox, {KEEPS}."
    )
    if vm and not f.ip_forward:
        lines.append("Turns on IPv4 forwarding, net.ipv4.ip_forward, for machines.")
    if vm and box.asks("iptables", "-n", "-L", "DOCKER-USER"):
        lines.append(
            "Puts two rules at the top of iptables' DOCKER-USER chain that let only "
            "machines' route out through. A rule put above them later, or a tool that "
            "rewrites the chain, cuts machines off until the next machine starts."
        )
    if f.nftables_flushes:
        lines.append(
            "nftables.service is enabled, and /etc/nftables.conf empties every table: "
            "a restart of it removes hostbox's table for up to 2 seconds, until "
            "hostboxd loads it again."
        )
    details = _services(f)
    if f.containers or f.docker_denied or f.memory_users:
        details.insert(0, workload_summary(f))
    head = f"This host runs other work: {'; '.join(details)}."
    said = "Installing hostbox changes this for the whole host:"
    return [*[head] * bool(others(f)), said, *(f"- {line}" for line in lines)]
