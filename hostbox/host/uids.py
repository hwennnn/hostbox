"""Allocate host user ID ranges without overlapping existing reservations."""

import re
from collections.abc import Iterator

from hostbox.host.box import Box, read
from hostbox.runtime.uid_claims import UidBlock, configured

SUBUID, SUBGID = "/etc/subuid", "/etc/subgid"
SUBORDINATE_ROW = re.compile(r"^([^:#\s][^:]*):(\d+):(\d+)$", re.M)
ID_ROW = re.compile(r"^([^:#+-][^:]*):[^:]*:(\d+):(?:(\d+):)?", re.M)
ALIGN, LIMIT = 1_000_000, 2**31


def span(block: UidBlock) -> str:
    return f"{block.first} to {block.last}"


def _rows(text: str) -> list[tuple[str, int, int]]:
    rows = [(row[0], int(row[1]), int(row[2])) for row in SUBORDINATE_ROW.findall(text)]
    return [(owner, first, count) for owner, first, count in rows if count > 0]


def _moves(block: UidBlock, path: str, text: str) -> Iterator[str]:
    rows = _rows(text)
    spare = max([block.last + 1, *(first + count for _, first, count in rows)])
    for owner, first, count in rows:
        inside = first <= block.last and first + count > block.first
        held = f"{owner}:{first}:{count}"
        if inside and owner != "hostbox":
            # usermod --del-subuids refuses an account that is logged in.
            yield (
                f"{path} gives {owner} {first} to {first + count - 1}: sudo sed -i "
                f"'s/^{held}$/{owner}:{spare}:{count}/' {path}"
            )
            spare += count


def holders(b: UidBlock, ids: str, subuid: str, subgid: str) -> list[str]:
    """Each account or group that holds part of the block, and the line that moves it.
    `ids` is /etc/passwd and /etc/group together: a row of either names an id."""
    def inside(found: str) -> bool:
        return bool(found) and b.first <= int(found) <= b.last

    rows = ID_ROW.findall(ids)
    users = [
        f"{name} has uid {uid}: sudo usermod --uid <a uid under {b.first}> {name}"
        for name, uid, gid in rows
        if gid and inside(uid)
    ]
    users += [
        f"{name} has gid {gid or uid}: sudo groupmod --gid <a gid under {b.first}> "
        f"<its group>"
        for name, uid, gid in rows
        if inside(gid or uid) and not (gid and inside(uid))
    ]
    return [*users, *_moves(b, SUBUID, subuid), *_moves(b, SUBGID, subgid)]


def chosen(ids: str, subuid: str, subgid: str) -> tuple[UidBlock | None, str]:
    """The default block when nothing holds part of it, else the first block at a
    multiple of ALIGN that no uid, gid or other account's subordinate range is in."""
    default = configured({})
    taken = holders(default, ids, subuid, subgid)
    firsts = [default.first] if not taken else range(ALIGN, LIMIT, ALIGN)
    for first in firsts:
        block = UidBlock(first, default.count)
        if block.last < LIMIT and not holders(block, ids, subuid, subgid):
            break
    else:
        return None, f"no {default.count} ids clear of every account fit under {LIMIT}"
    who = "; ".join(said.split(": ")[0] for said in taken)
    why = f", since {span(default)} are taken: {who}" if taken else ""
    return block, f"{span(block)} are free; the installer reserves them{why}"


def reserved(block: UidBlock, text: str) -> bool:
    return f"hostbox:{block.first}:{block.count}" in text.splitlines()


def reserve(box: Box, block: UidBlock) -> None:
    flags: list[str] = []
    for path, flag in ((SUBUID, "--add-subuids"), (SUBGID, "--add-subgids")):
        if not reserved(block, read(box, path)):
            box.at(path).touch()
            flags += [flag, f"{block.first}-{block.last}"]
    if flags:
        box.run(("usermod", *flags, "hostbox"))


def guest_block(box: Box) -> UidBlock | None:
    """The one block both files give the hostbox account."""
    count = configured({}).count

    def firsts(path: str) -> set[int]:
        rows = SUBORDINATE_ROW.findall(read(box, path))
        return {int(r[1]) for r in rows if r[0] == "hostbox" and int(r[2]) == count}

    both = firsts(SUBUID) & firsts(SUBGID)
    return UidBlock(both.pop(), count) if len(both) == 1 else None
