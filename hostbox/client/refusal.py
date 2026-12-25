"""Format proxy refusals for command output."""

from hostbox.egress.proxy import literal


def refused_line(machine: str, refused: list[str], person: bool = False) -> str:
    """hostbox's word after a failed exec, naming at most 3 hosts, and the command
    only for those an allowlist can let through: a hostname, on port 443. To a
    person at the CLI it names the CLI's commands, to an agent the tools."""
    more = f" and {len(refused) - 3} more" if len(refused) > 3 else ""
    said = (
        f"{'hostbox: the' if person else 'The'} egress proxy refused "
        f"{', '.join(refused[:3])}{more} while this ran, which may be why it failed."
    )
    split = [named.rpartition(":") for named in refused[:3]]
    hosts = dict.fromkeys(h for h, _, port in split if port == "443" and not literal(h))
    if hosts:
        tell = "" if person else "tell the person: on the host, "
        said += (
            f" If its list was why, {tell}hostbox set {machine} "
            f"{' '.join(f'--allow {h}' for h in hosts)} adds it."
        )
    if len(hosts) < len(split):
        said += " The proxy reaches only hostnames on port 443, whatever the list."
    egress = f"hostbox egress {machine}" if person else "get_machine_egress"
    return f"{said} {egress} lists its connections."
