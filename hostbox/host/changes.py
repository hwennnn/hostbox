from hostbox.host.box import Box
from hostbox.host.checks import pool_made, workload_summary
from hostbox.host.plan import Pool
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


def listed(
    box: Box, f: HostFacts, pool: Pool, vm: bool, wanted: list[str], block: UidBlock
) -> list[str]:
    """Each change this install makes for the whole host, with its number."""
    made, lines = pool_made(f), []
    if wanted:
        lines.append(f"Installs {joined(wanted)} from the distribution's packages.")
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
        f"{pool.slice_memory_max_mib} MiB with what runs them, of the "
        f"{f.mem_available_mib} MiB available now, and {pool.slice_cpus} of the "
        f"{f.cpus} CPUs, shared with what runs here."
    )
    if f.swap_used_mib:
        lines.append(
            f"{f.swap_used_mib} of {f.swap_total_mib} MiB of swap is in use, and the "
            "memory above counts it as taken, since what is swapped out is read back. "
            "Machines never use swap."
        )
    if f.dirty[:2] != (DIRTY_BYTES, DIRTY_BACKGROUND_BYTES):
        lines.append(
            "Sets how much written data every program here may keep in memory "
            f"before it goes to disk: vm.dirty_bytes from {before(f, 0)} to 64 MiB, "
            f"and vm.dirty_background_bytes from {before(f, 1)} to 16 MiB. What that "
            "costs a database here was not measured."
        )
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
    return [head, said, *(f"- {line}" for line in lines)]
