import os
import sys
from contextlib import closing
from dataclasses import asdict, replace

from hostbox.cli import clients
from hostbox.cli.commands import counted, older, show, table
from hostbox.cli.host import held, owner, target
from hostbox.cli.template import size, unlisted
from hostbox.cli.terminal import inert, legible
from hostbox.client.client import Client, HostboxError, made_here
from hostbox.client.hosts import reach
from hostbox.host import debian, working
from hostbox.host import install as host
from hostbox.host.checks import Finding, Report, Verdict, report
from hostbox.host.install import pool_memory, saved_pool_line
from hostbox.host.plan import pool_description
from hostbox.host.probe import probe
from hostbox.host.sparse import vm_disk_line
from hostbox.isolation.attacks import ATTACKS, host_root
from hostbox.isolation.lab import ROOMLESS, DidNotRun, Lab, NoRoom, busy, crowd_room
from hostbox.isolation.microvm import MICROVM

NO_HOST_ROOT = "this row reaches into the egress proxy: that needs root on a Linux host"
ALLOWLIST = {"mode": "allowlist", "hosts": ["pypi.org"]}
VERDICTS = ("held", "failed", "unproven", "skipped", "not applicable")
VERDICT = {
    "ready": "Ready: every row this install runs held.",
    "failed": "Not ready: a row failed.",
    "unproven": "Not ready, and no row failed: a row not shown here is not a pass.",
}
UNPROVEN_EXIT = 6
ON_A_NETWORK = (9, 10, 11)
PRUNES = (
    "the engine reported {} prunes, and hostboxd put back {} holders or template tags, "
    "since hostboxd started: another tool here prunes Docker"
)
TAKES = (
    "Disks and snapshots, and each template version a machine or a snapshot names "
    "or a create gets, are safe, but an older version nothing names can go"
)
SKIP = (
    "have that tool skip hostbox's holders, as "
    "`docker container prune --filter label!=hostbox.hold` does"
)

MOVE = (
    "A machine keeps the version it was made from. To move one, stop it, save it with "
    "hostbox snapshot save MACHINE --name NAME, and make a new machine with hostbox "
    "create --snapshot NAME --template ID: it holds a copy of /data, where home is, "
    "on the newest version, with a new id and the settings create gives it"
)
OLD_AGENTS = "{0} a guest agent from before this release: {2}"
HUGE_NEVER = (
    "The host's transparent huge pages are set to never, so every machine's memory "
    "is in 4 KiB pages, and on a nested host a guest that touches much memory is "
    "slow: a cold build takes minutes instead of seconds. As root, echo madvise > "
    "/sys/kernel/mm/transparent_hugepage/enabled gives them to the processes that ask, "
    "as each microVM does, until a reboot; a machine gets them at its next start"
)
HUGE_LOW = (
    "{0} less than half of {1} memory on huge pages: {2}. A machine booted by an "
    "older release, or resumed on a host with no /dev/userfaultfd, stays on 4 KiB "
    "pages until it is stopped and started, and one with an odd memMiB always does; "
    "otherwise the host had too few free 2 MiB blocks as it booted or resumed"
)
CLOCK_BEHIND = (
    "After a resume from a suspend, a guest's clock stays behind by the time it was "
    "suspended"
)
NEW_AGENT = (
    "A stop and start keeps the agent, since it is part of the root filesystem of "
    "the machine's template version. A version this release made has its agent: "
    "sudo hostbox template build ID makes one, and hostbox doctor then names in its "
    "Templates row the machines on the older version and how to move each"
)
OLDER = "{} an older version of {} template: {}; hostbox ls marks each"
GONE = (
    "{} a version of {} template that is no longer on this host: {}; hostbox "
    "template ls lists the versions it has"
)


MISSING = (
    "{} missing, and nothing can be made from {}: the host no longer has the copy, "
    "as when another tool removed volumes or a folder of hostbox's. {}"
)
ORPHANS = (
    "{} that nothing of this install names hold {}, which no machine or snapshot "
    "can use. Verify the selected host before reviewing sizes with hostbox admin gc"
)
OUTSIDE = "{} saved before the pool {} still outside it, where a prune can take {}"
NO_ROOM = "Free space in the pool on the host being checked"
NOT_ITS_OWN = (
    "On the host being checked, use docker volume inspect to identify the volume "
    "and ask its owner to resolve the name conflict"
)


def answer(box, path: str) -> dict | None:
    try:
        with closing(owner(box)) as client:
            return client.request("GET", path, budget=0, timeout=5)
    except (HostboxError, OSError):
        return None


def pruned(box) -> tuple[Finding, ...]:
    """A prune the engine reported, or a holder put back, since hostboxd started is
    evidence another tool prunes."""
    pool = answer(box, "/v1/pool") or {}
    seen, back = pool.get("prunesSeen", 0), pool.get("holdersPutBack", 0)
    if not (seen or back):
        return ()
    said = ". ".join((PRUNES.format(seen, back), TAKES, SKIP))
    return (Finding("Prunes", Verdict.WARN, said),)


def orphaned(box) -> tuple[Finding, ...]:
    found = (answer(box, "/v1/pool") or {}).get("orphans") or {}
    kinds = [("disks", "orphan disk"), ("snapshots", "orphan snapshot")]
    said = [counted(found[k], noun) for k, noun in kinds if found.get(k)]
    if not said:
        return ()
    held = size(found.get("bytes", 0))
    return (Finding("Orphans", Verdict.WARN, ORPHANS.format(" and ".join(said), held)),)


def outside_said(found: dict) -> str | None:
    count, failed = found.get("snapshots", 0), found.get("failed", [])
    if not count:
        return None
    one = count == 1
    said = [OUTSIDE.format(counted(count, "snapshot"), "is" if one else "are",
                           "it" if one else "them")]  # fmt: skip
    if waiting := count - len(failed):
        said.append(f"{waiting} wait{'s' * (waiting == 1)} to move")
    if failed:
        why = [f"{f['name']}: {f.get('reason', f['reasonCode'])}" for f in failed]
        shown = "; ".join(why[:5])
        more = f", and {len(failed) - 5} more" * (len(failed) > 5)
        soonest = min(f["nextTryAt"] for f in failed)
        said.append(f"{len(failed)} could not move: {shown}{more}")
        said.append(f"The next try is at {soonest}")
    codes = {f["reasonCode"] for f in failed}
    said += [NO_ROOM] * ("no_room" in codes)
    said += [NOT_ITS_OWN] * ("not_own_volume" in codes)
    return ". ".join(said)


def outside_pool(box) -> tuple[Finding, ...]:
    found = (answer(box, "/v1/pool") or {}).get("outsidePool") or {}
    said = outside_said(found)
    return (Finding("Outside pool", Verdict.WARN, said),) if said else ()


def older_holders_said(found: dict) -> str:
    count, names = found.get("count", 0), found.get("names") or []
    if not count:
        return ""
    shown = ", ".join(names[:5]) + (f", and {count - 5} more" if count > 5 else "")
    return (
        f"{count} holders an older release made pin their images"
        f"{': ' + shown if names else ''}. They are safe to leave: hostbox never "
        "removes one, since another install on this engine may need it. "
        "Check ownership on that engine before considering removal"
    )


def older_holders(box) -> tuple[Finding, ...]:
    said = older_holders_said((answer(box, "/v1/pool") or {}).get("olderHolders") or {})
    return (Finding("Older holders", Verdict.NOTE, said),) if said else ()


def old_agents_said(found: dict) -> str:
    count, old = found.get("count", 0), found.get("machines") or []
    if not count:
        return ""
    said = [listed([m["name"] for m in old], OLD_AGENTS, count).removesuffix(": ")]
    seedless = [m["name"] for m in old if "reseed" in m["lacks"]]
    if any("clock" in m["lacks"] for m in old):
        said.append(CLOCK_BEHIND)
    if seedless:
        whose = "each" if len(seedless) == len(old) else listed(seedless, "{2}")
        said[-1] += (f", and the kernel of {whose} gets no fresh random bytes, so it "
                     "goes on drawing from the random pool it was suspended with")
    return ". ".join([*said, NEW_AGENT])


def old_agents(box) -> tuple[Finding, ...]:
    said = old_agents_said((answer(box, "/v1/pool") or {}).get("oldAgents") or {})
    return (Finding("Guest agents", Verdict.WARN, said),) if said else ()


def huge_pages_said(found: dict) -> tuple[Verdict, str] | None:
    host, machines = found.get("host"), found.get("machines") or []
    if host is None:
        return None
    if host == "never":
        return Verdict.WARN, HUGE_NEVER
    low = [f"{m['name']} ({m['hugeMiB']} of {m['rssMiB']} MiB)"
           for m in machines if m["hugeMiB"] * 2 < m["rssMiB"]]  # fmt: skip
    if low:
        many = len(low) > 1
        shown = ", ".join(low[:5]) + ", and more" * (len(low) > 5)
        count = f"{len(low)} machine{'s have' if many else ' has'}"
        return Verdict.NOTE, HUGE_LOW.format(count, "their" if many else "its", shown)
    if not machines:
        return Verdict.OK, f"{host}: machines get them at their start"
    huge, rss = (sum(m[k] for m in machines) for k in ("hugeMiB", "rssMiB"))
    said = f"{huge} of the {rss} MiB running machines use are on them"
    return Verdict.OK, f"{host}: {said}"


def huge_pages(box) -> tuple[Finding, ...]:
    said = huge_pages_said((answer(box, "/v1/pool") or {}).get("hugePages") or {})
    return (Finding("Huge pages", *said),) if said else ()


def missing(box) -> tuple[Finding, ...]:
    found = (answer(box, "/v1/snapshots") or {}).get("snapshots", [])
    names = [s["name"] for s in found if s["state"] == "missing"]
    if not names:
        return ()
    one = len(names) == 1
    count = "1 snapshot is" if one else f"{len(names)} snapshots are"
    rm = "Verify the host before deleting missing snapshots: " + ", ".join(names)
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


def listed(names: list[str], said: str, total: int = 0) -> str:
    total = total or len(names)
    many = total > 1
    count = f"{total} machine" + ("s run" if many else " runs")
    shown = ", ".join(names[:5]) + (f", and {total - 5} more" * (total > 5))
    return said.format(count, "their" if many else "its", shown)


def older_machines(box) -> tuple[Finding, ...]:
    older_ones, gone = named(box)
    said = [listed(older_ones, OLDER)] * bool(older_ones)
    said += [listed(gone, GONE)] * bool(gone)
    if not said:
        return ()
    return (Finding("Templates", Verdict.WARN, ". ".join([*said, MOVE])),)


def unlisted_hosts(box) -> tuple[Finding, ...]:
    found = (answer(box, "/v1/templates") or {}).get("templates", [])
    said = unlisted(found, lambda: answer(box, "/v1/host") or {})
    return (Finding("Templates", Verdict.WARN, ". ".join(said)),) if said else ()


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
    if attack.needs_crowd and (short := crowd_room(lab.client, lab.crowd)):
        return {"row": attack.row, "attack": attack.title, "verdict": "skipped",
                "said": f"{ROOMLESS}{short}"}  # fmt: skip
    if attack.needs_guest_root and not lab.guest_root:
        said = "this row needs root in the guest, which only the test template has"
        return {"row": attack.row, "attack": attack.title,
                "verdict": "not applicable", "said": said}  # fmt: skip
    if attack.needs_host_root and not host_root():
        return {"row": attack.row, "attack": attack.title, "verdict": "skipped",
                "said": NO_HOST_ROOT}  # fmt: skip
    unproven = room = None
    try:
        found = lab.contain(attack)
        problems, unproven = found.problems, found.unproven
        if not unproven and not attack.held(found.evidence):
            problems = [*problems, f"the limit did not hold: {found.evidence}"]
    except NoRoom as why:
        problems, room = [], f"{ROOMLESS}{why}"
    except HostboxError as why:
        problems = [*lab.seen, f"hostboxd refused: {why.error}"]
    except DidNotRun as why:
        problems = [*lab.seen, f"the attack did not run: {why}"]
    finally:
        lab.clean()
    verdict = "failed" if problems else "skipped" if room else None
    verdict = verdict or ("unproven" if unproven else "held")
    said = "; ".join(problems) or room or unproven or attack.unchecked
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


def contained(client: Client, attacks: dict, lab=Lab, ended=lambda row: None) -> dict:
    """Every row, each given to `ended` as it ends."""
    size = crowd(client)
    rows = []

    def keep(row: dict) -> None:
        rows.append(row)
        ended(row)

    for attack in attacks.values():
        keep(tried(lab(client, crowd=size), attack))
        if attack.row in ON_A_NETWORK:
            keep(on_allowlist(lab(client, crowd=size), attack))
    said = ", ".join(
        f"{sum(row['verdict'] == verdict for row in rows)} {verdict}"
        for verdict in VERDICTS
    )
    unshown = [
        f"row {row['row']}, {row['attack']}: {row['said']}"
        for row in rows if row["verdict"] in ("unproven", "skipped")
    ]  # fmt: skip
    failed = any(row["verdict"] == "failed" for row in rows)
    verdict = "failed" if failed else "unproven" if unshown else "ready"
    return {
        "rows": rows, "ready": verdict == "ready", "verdict": verdict,
        "summary": "\n".join([f"{said}.", VERDICT[verdict], *unshown]),
    }  # fmt: skip


def isolation_line(row: dict, wide: int) -> str:
    """One row of the table, whose columns are as wide as they can come to need, since
    each is printed as its attack ends, minutes before the last."""
    cells = str(row["row"]).ljust(2), row["attack"].ljust(wide)
    cells += row["verdict"].ljust(max(map(len, VERDICTS))), row["said"]
    return "  ".join(map(inert, cells)).rstrip()


HEAD = {"row": "#", "attack": "ATTACK", "verdict": "VERDICT", "said": "SAID"}
WHILE = "{} attacks, most of them 40 seconds or more, each shown as it ends.\n"


def isolated(client: Client, args) -> dict:
    vm = client.host()["runtime"]["kind"] == "firecracker"
    attacks = MICROVM if vm else ATTACKS
    if said := busy(client, attacks.values(), crowd(client)):
        raise HostboxError(made_here("no_capacity", said, True), 503)
    if args.json:
        return contained(client, attacks)
    twice = sum(attack.row in ON_A_NETWORK for attack in attacks.values())
    wide = max(len(attack.title) for attack in attacks.values()) + len(", allowlist")
    print(legible(WHILE.format(len(attacks) + twice)))
    print(isolation_line(HEAD, wide), flush=True)
    found = contained(client, attacks, ended=lambda row: print(
        legible(isolation_line(row, wide)), flush=True
    ))  # fmt: skip
    print(legible(f"\n{found['summary']}"))
    return found


def run(_: None, args) -> int:
    if args.isolation:
        with reach(None) as client:
            found = isolated(client, args)
        if args.json:
            show(args, found, "")
        return {"ready": 0, "failed": 1}.get(found["verdict"], UNPROVEN_EXIT)
    facts, box = probe(), target()
    now = pool_memory(box, facts, lambda: held(box))
    found = report(facts, brief=not args.json, now=now)
    more = upgrade_left(box) + copies_left(box) + packages(box) + pruned(box)
    more += missing(box) + orphaned(box) + outside_pool(box) + older_machines(box)
    more += older_holders(box) + old_agents(box) + huge_pages(box) + unlisted_hosts(box)
    found = replace(found, findings=found.findings + more)
    mac = vm_disk_line() if sys.platform == "darwin" else None
    said, found = text(found, mac, saved_pool_line(box, facts)), asdict(found)
    if not (os.geteuid() == 0 and os.environ.get("SUDO_USER")):  # Root's are not.
        found["clients"] = clients.looked()
        said += f"\n\nClients:\n{clients.text(found['clients'])}"
    show(args, found, said)
    return 0 if found["ready"] else 1
