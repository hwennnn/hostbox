"""What a rollback undoes: the database now against the backup it restores."""

import sqlite3
from collections.abc import Mapping
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

from hostbox import durable

GC = "sudo hostbox admin gc --disks --snapshots"
ORPHANS = "leave their disks as orphans"
KEYS = {"machines": "id", "snapshots": "id", "tokens": "id", "secrets": "name"}
# What an owner or an agent sets on a machine, and not what running it changes.
SETTINGS = (
    "name", "vcpus", "mem_mib", "disk_gib", "priority", "idle_action",
    "idle_after_seconds", "max_run_minutes", "delete_at", "egress_mode",
    "egress_hosts", "secrets", "metadata", "env", "start_on_boot",
)  # fmt: skip


@dataclass(frozen=True)
class Undone:
    lines: tuple[str, ...] = ()
    orphans: tuple[str, ...] | None = ()
    revoked: dict[str, str] = field(default_factory=dict)


def tables(path: Path, flags: str) -> dict[str, dict[str, dict]]:
    with closing(sqlite3.connect(f"file:{path}?mode=ro{flags}", uri=True)) as data:
        data.row_factory = sqlite3.Row
        rows = {k: data.execute(f"SELECT * FROM {k}") for k in KEYS}
        return {k: {r[id]: dict(r) for r in rows[k]} for k, id in KEYS.items()}


def named(rows: Mapping[str, dict], other: Mapping = {}) -> list[str]:
    return [f"{row['name']} ({key})" for key, row in rows.items() if key not in other]


def moved(now: dict, then: dict) -> str:
    said = [f"{now['state']} now, {then['state']} after"]
    said *= now["state"] != then["state"]
    changed = [k for k in SETTINGS if k in then and now[k] != then[k]]
    if changed:
        were = "they were" if changed[1:] else "it was"
        said.append(f"{' and '.join(changed)} as {were}")
    return f"{now['name']} ({now['id']}: {'; '.join(said)})" if said else ""


def undone(database: Path, backup: Path) -> Undone:
    """Read so that nothing is made beside a file, where SQLite would otherwise make a
    WAL and leave it: the backup always, and the database when it has no WAL."""
    wal = Path(f"{database}-wal").exists()
    now = tables(database, "" if wal else "&immutable=1")
    then = tables(backup, "&immutable=1")
    live, was = (
        {k: m for k, m in rows["machines"].items() if m["state"] != "deleted"}
        for rows in (now, then)
    )
    tokens, kept = now["tokens"], then["tokens"]
    revoked = {k: t["revoked"] for k, t in tokens.items()
               if t["revoked"] and k in kept and not kept[k]["revoked"]}  # fmt: skip
    unrevoked = {k: t for k, t in tokens.items() if not t["revoked"]}
    stayed = {k: tokens[k] for k in revoked}
    made = named(live, then["machines"])
    moves = [said for k, m in live.items() if k in was and (said := moved(m, was[k]))]
    snaps = named(now["snapshots"], then["snapshots"])
    gone = named(then["snapshots"], now["snapshots"])
    secrets, had = now["secrets"], then["secrets"]
    rotated = [k for k, s in secrets.items() if k in had and s != had[k]]
    found = {
        "Tokens revoked since the upgrade stay revoked": named(stayed),
        "Tokens made since, which stop working": named(unrevoked, kept),
        f"Machines made since, which leave the list and {ORPHANS}": made,
        "Machines deleted since, which come back with no disk": named(was, live),
        "Machines changed since, which go back to how they were": moves,
        "Snapshots made since, which leave the list as orphans": snaps,
        "Snapshots deleted since, which come back with nothing saved": gone,
        "Secrets made since, which are gone": [k for k in secrets if k not in had],
        "Secrets removed since, which come back": [k for k in had if k not in secrets],
        "Secrets changed since, which get their old value back": rotated,
    }
    lines = tuple(f"  {said} ({len(items)}): {', '.join(items)}"
                  for said, items in found.items() if items)  # fmt: skip
    return Undone(lines, (*made, *snaps), revoked)


def read(database: Path, backup: Path) -> Undone:
    """A half-done upgrade leaves the newer schema, and this never stops the way out."""
    try:
        return undone(database, backup)
    except (sqlite3.Error, LookupError) as why:
        what = f"no column {why}" if isinstance(why, KeyError) else why
        said = f"  The database now cannot be read ({what}), so this cannot list it: "
        again = "  Tokens revoked since the upgrade work again until revoked once more."
        return Undone((f"{said}everything since the upgrade is undone.", again), None)


def notice(previous: str, found: Undone) -> list[str]:
    head = f"The rollback to {previous} restores the database as it was before the "
    head += "upgrade, and undoes these changes made since:"
    return [head, *found.lines] if found.lines else []


def since(asked: list[str], found: Undone, previous: str) -> list[str]:
    if not asked:
        return notice(previous, found)
    more = [line for line in found.lines if line not in asked]
    head = "While hostboxd stopped, it wrote more, and the rollback undoes this too:"
    return [head, *more] if more else []


def left(found: Undone) -> list[str]:
    then = f"{GC} lists what is left, and with --yes removes it."
    if found.orphans is None:
        return [f"Disks and snapshots made since the upgrade stay. {then}"]
    orphans = ", ".join(found.orphans)
    return [f"Left as orphans: {orphans}. {then}"] if orphans else []


def carry(backup: Path, revoked: Mapping[str, str]) -> None:
    """Into the backup, whole, so a rollback run again by either version keeps it."""
    if not revoked:
        return
    source = f"file:{backup}?mode=ro&immutable=1"
    with closing(sqlite3.connect(source, uri=True)) as then:
        with closing(sqlite3.connect(":memory:")) as copy:
            then.backup(copy)
            with copy:
                copy.executemany(
                    "UPDATE tokens SET revoked = ? WHERE id = ? AND revoked IS NULL",
                    [(at, id) for id, at in revoked.items()],
                )
            data = copy.serialize()
    durable.publish(backup, lambda fresh: fresh.write(data))
