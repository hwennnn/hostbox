import os
import sys
from contextlib import closing
from dataclasses import asdict, replace

from hostbox.cli.commands import counted, older, show, table
from hostbox.cli.host import held, owner, target
from hostbox.cli.template import size
from hostbox.client.client import Client, HostboxError
from hostbox.client.hosts import reach
from hostbox.host import debian, working
from hostbox.host import install as host
from hostbox.host.checks import Finding, Report, Verdict, report
from hostbox.host.install import pool_memory, saved_pool_line
from hostbox.host.plan import pool_description
from hostbox.host.probe import probe
from hostbox.host.sparse import vm_disk_line
from hostbox.isolation.attacks import ATTACKS, host_root
from hostbox.isolation.lab import DidNotRun, Lab
from hostbox.isolation.microvm import MICROVM

NO_HOST_ROOT = "this row reaches into the egress proxy: that needs root on a Linux host"
ALLOWLIST = {"mode": "allowlist", "hosts": ["pypi.org"]}
ON_A_NETWORK = (9, 10, 11)
PRUNES = (
    "hostboxd put back {} holders or template tags since it started: another tool "
    "here prunes Docker. Pool disks and snapshots are safe, but a template version no "
    "machine runs can go, and what needs it cannot start; have that tool skip "
    "hostbox's holders, as `docker container prune --filter label!=hostbox.hold` does"
)

MOVE = (
    "A machine keeps the version it was made from. To move one, stop it, save it with "
    "hostbox snapshot save MACHINE --name NAME, and make a new machine with hostbox "
    "create --snapshot NAME --template ID: it holds a copy of /data, where home is, "
    "on the newest version, with a new id and the settings create gives it"
)
OLDER = "{} an older version of {} template: {}; hostbox ls marks each"
GONE = (
    "{} a version of {} template that is no longer on this host: {}; hostbox "
    "template ls lists the versions it has"
)


MISSING = (
    "{} missing, and nothing can be made from {}: the host no longer has the copy, "
    "as when another tool removed volumes or a folder of hostbox's; run {}"
)
ORPHANS = (
    "{} that nothing of this install names hold {}, which no machine or snapshot "
    "can use; hostbox admin gc lists each with its size, and removes them with "
    "--disks --snapshots --yes"
)


def answer(box, path: str) -> dict | None:
    try:
        with closing(owner(box)) as client:
            return client.request("GET", path, budget=0, timeout=5)
    except (HostboxError, OSError):
        return None


def pruned(box) -> tuple[Finding, ...]:
    """A holder put back since hostboxd started is evidence another tool prunes."""
    count = (answer(box, "/v1/pool") or {}).get("holdersPutBack", 0)
    return (Finding("Prunes", Verdict.WARN, PRUNES.format(count)),) if count else ()


def orphaned(box) -> tuple[Finding, ...]:
    found = (answer(box, "/v1/pool") or {}).get("orphans") or {}
    kinds = [("disks", "orphan disk"), ("snapshots", "orphan snapshot")]
    said = [counted(found[k], noun) for k, noun in kinds if found.get(k)]
    if not said:
        return ()
    held = size(found.get("bytes", 0))
    return (Finding("Orphans", Verdict.WARN, ORPHANS.format(" and ".join(said), held)),)


def missing(box) -> tuple[Finding, ...]:
    found = (answer(box, "/v1/snapshots") or {}).get("snapshots", [])
    names = [s["name"] for s in found if s["state"] == "missing"]
    if not names:
        return ()
    one = len(names) == 1
    count = "1 snapshot is" if one else f"{len(names)} snapshots are"
    rm = ", ".join(f"hostbox snapshot rm {name}" for name in names)
    said = MISSING.format(count, "it" if one else "them", rm)
    return (Finding("Snapshots", Verdict.WARN, said),)


def named(box) -> tuple[list[str], list[str]]:
    """The machines on an older version, and those whose version the runtime no
    longer lists, from every page, with no retry, so a hostboxd that is down costs
    one refusal."""
    machines, asked = [], {"limit": 200}
    try:
        with closing(owner(box)) as client:
            listing = client.request("GET", "/v1/templates", budget=0, timeout=5)
            while True:
                page = client.request(
                    "GET", "/v1/machines", params=asked, budget=0, timeout=5
                )
                machines += page["machines"]
                if not page["nextCursor"]:
                    break
                asked["cursor"] = page["nextCursor"]
        have = {(x["id"], x["version"]) for x in listing["templates"]}
        on = [(m["name"], *(m["template"][k] for k in ("id", "version")))
              for m in machines]  # fmt: skip
    except (HostboxError, OSError, KeyError, TypeError):
        return [], []
    ids = {id for id, _ in have}
    gone = [n for n, id, v in on if id in ids and (id, v) not in have]
    return sorted(m["name"] for m in machines if older(m)), sorted(gone)


def listed(names: list[str], said: str) -> str:
    many = len(names) > 1
    count = f"{len(names)} machine" + ("s run" if many else " runs")
    shown = ", ".join(names[:5]) + (f", and {len(names) - 5} more" * (len(names) > 5))
    return said.format(count, "their" if many else "its", shown)


def older_machines(box) -> tuple[Finding, ...]:
    older_ones, gone = named(box)
    said = [listed(older_ones, OLDER)] * bool(older_ones)
    said += [listed(gone, GONE)] * bool(gone)
    if not said:
        return ()
    return (Finding("Templates", Verdict.WARN, ". ".join([*said, MOVE])),)


def packages(box) -> tuple[Finding, ...]:
    return (found,) if (found := debian.finding(box)) else ()


def upgrade_left(box) -> tuple[Finding, ...]:
    line = host.unfinished_line(host.left_unfinished(box))
    return (Finding("Upgrade", Verdict.WARN, line),) if line else ()


def copies_left(box) -> tuple[Finding, ...]:
    line = working.left(box)
    return (Finding("Release copies", Verdict.WARN, line),) if line else ()


def text(
    found: Report, mac: str | None = None, saved: str = "not in the config"
) -> str:
    lines = [table([(f.verdict, f.check, f.said) for f in found.findings])]
    if saved != "not in the config":
        lines.append(f"Pool: {saved}.")
    elif found.pool:
        limited = any(
            f.check == "Disk limit" and f.verdict == "ok" for f in found.findings
        )
        lines.append(f"A pool sized now: {pool_description(found.pool, limited)}.")
    if found.isolation:
        lines.append(found.isolation["statement"])
    if mac:
        lines.append(mac)
    return "\n\n".join([*lines, found.summary])


def tried(lab: Lab, attack) -> dict:
    if attack.needs_disk_limit and not lab.disk_limit:
        said = "this install has no disk_pool, so nothing limits a disk"
        return {"row": attack.row, "attack": attack.title, "verdict": "skipped",
                "said": said}  # fmt: skip
    if attack.needs_crowd and not lab.crowd:
        said = "the pool has no room for a crowd, so nothing shows the shares"
        return {"row": attack.row, "attack": attack.title, "verdict": "skipped",
                "said": said}  # fmt: skip
    if attack.needs_guest_root and not lab.guest_root:
        said = "this row needs root in the guest, which only the test template has"
        return {"row": attack.row, "attack": attack.title, "verdict": "skipped",
                "said": said}  # fmt: skip
    if attack.needs_host_root and not host_root():
        return {"row": attack.row, "attack": attack.title, "verdict": "skipped",
                "said": NO_HOST_ROOT}  # fmt: skip
    unproven = None
    try:
        found = lab.contain(attack)
        problems, unproven = found.problems, found.unproven
        if not unproven and not attack.held(found.evidence):
            problems = [*problems, f"the limit did not hold: {found.evidence}"]
    except HostboxError as why:
        problems = [f"hostboxd refused: {why.error}"]
    except DidNotRun as why:
        problems = [f"the attack did not run: {why}"]
    finally:
        lab.clean()
    verdict = "failed" if problems else "skipped" if unproven else "held"
    said = "; ".join(problems) or unproven or attack.unchecked
    return {"row": attack.row, "attack": attack.title, "verdict": verdict,
            "said": said}  # fmt: skip


def on_allowlist(lab: Lab, attack) -> dict:
    """The same row on a machine with a network: rows 9 and 11 also probe from the
    proxy, which has a route out."""
    lab.egress = ALLOWLIST
    probes = attack.row != 10 or attack.needs_host_root
    return tried(lab, replace(
        attack, title=f"{attack.title}, allowlist", needs_host_root=probes
    ))  # fmt: skip


def crowd(client: Client) -> int:
    slots = client.host()["pool"]["maxInstances"]
    return max(0, min((os.cpu_count() or 1) + 1, slots - 3))


def contained(client: Client, attacks: dict, lab=Lab) -> dict:
    size = crowd(client)
    rows = []
    for attack in attacks.values():
        rows.append(tried(lab(client, crowd=size), attack))
        if attack.row in ON_A_NETWORK:
            rows.append(on_allowlist(lab(client, crowd=size), attack))
    held, failed, skipped = (
        sum(row["verdict"] == verdict for row in rows)
        for verdict in ("held", "failed", "skipped")
    )
    said = f"{held} held, {failed} failed, {skipped} skipped."
    return {
        "rows": rows, "ready": failed == 0,
        "summary": f"{said} A skipped row is not a pass.",
    }  # fmt: skip


def isolation_text(found: dict) -> str:
    rows = [("#", "ATTACK", "VERDICT", "SAID")]
    rows += [
        (str(row["row"]), row["attack"], row["verdict"], row["said"])
        for row in found["rows"]
    ]
    return f"{table(rows)}\n\n{found['summary']}"


def run(_: None, args) -> int:
    if args.isolation:
        with reach(None) as client:
            vm = client.host()["runtime"]["kind"] == "firecracker"
            found = contained(client, MICROVM if vm else ATTACKS)
        show(args, found, isolation_text(found))
        return 0 if found["ready"] else 1
    facts, box = probe(), target()
    now = pool_memory(box, facts, lambda: held(box))
    found = report(facts, brief=not args.json, now=now)
    more = upgrade_left(box) + copies_left(box) + packages(box) + pruned(box)
    more += missing(box) + orphaned(box) + older_machines(box)
    found = replace(found, findings=found.findings + more)
    mac = vm_disk_line() if sys.platform == "darwin" else None
    show(args, asdict(found), text(found, mac, saved_pool_line(box, facts)))
    return 0 if found.ready else 1
