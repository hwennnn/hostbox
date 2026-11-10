import os
from dataclasses import asdict

from hostbox.cli.commands import show, table
from hostbox.client.client import Client, HostboxError
from hostbox.client.hosts import reach
from hostbox.host.checks import Report, report
from hostbox.host.plan import pool_line
from hostbox.host.probe import probe
from hostbox.isolation.attacks import ATTACKS, host_root
from hostbox.isolation.lab import DidNotRun, Lab
from hostbox.isolation.microvm import MICROVM

NO_HOST_ROOT = "this row reads the proxy's processes, which needs root on a Linux host"


def text(found: Report) -> str:
    lines = [table([(f.verdict, f.check, f.said) for f in found.findings])]
    if found.pool:
        lines.append(f"A pool sized now: {pool_line(found.pool)}.")
    if found.isolation:
        lines.append(found.isolation["statement"])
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
    try:
        found = lab.contain(attack)
        problems = found.problems
        if not attack.held(found.evidence):
            problems = [*problems, f"the limit did not fire: {found.evidence}"]
    except HostboxError as why:
        problems = [f"hostboxd refused: {why.error}"]
    except DidNotRun as why:
        problems = [f"the attack did not run: {why}"]
    finally:
        lab.clean()
    verdict = "failed" if problems else "held"
    return {"row": attack.row, "attack": attack.title, "verdict": verdict,
            "said": "; ".join(problems)}  # fmt: skip


def crowd(client: Client) -> int:
    slots = client.host()["pool"]["maxInstances"]
    return max(0, min((os.cpu_count() or 1) + 1, slots - 3))


def contained(client: Client, attacks: dict, lab=Lab) -> dict:
    size = crowd(client)
    rows = [tried(lab(client, crowd=size), attack) for attack in attacks.values()]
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
    found = report(probe())
    show(args, asdict(found), text(found))
    return 0 if found.ready else 1
