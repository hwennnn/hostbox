import re
from collections.abc import Iterator

from hostbox.host.box import Box, read
from hostbox.runtime.uid_claims import UID_COUNT, UID_END, UID_FLOOR

LAST = UID_END - 1
ROW = f"hostbox:{UID_FLOOR}:{UID_COUNT}"
SUBUID, SUBGID = "/etc/subuid", "/etc/subgid"
SUBORDINATE_ROW = re.compile(r"^([^:#\s][^:]*):(\d+):(\d+)$", re.M)
PASSWD_ROW = re.compile(r"^([^:#+-][^:]*):[^:]*:(\d+):", re.M)


def _moves(path: str, text: str) -> Iterator[str]:
    rows = [(row[0], int(row[1]), int(row[2])) for row in SUBORDINATE_ROW.findall(text)]
    spare = max([UID_END, *(first + count for _, first, count in rows)])
    for owner, first, count in rows:
        inside = count > 0 and first < UID_END and first + count > UID_FLOOR
        row = f"{owner}:{first}:{count}"
        if inside and row != ROW:
            # usermod --del-subuids refuses an account that is logged in.
            yield (
                f"{path} gives {owner} {first} to {first + count - 1}: sudo sed -i "
                f"'s/^{row}$/{owner}:{spare}:{count}/' {path}"
            )
            spare += count


def overlaps(passwd: str, subuid: str, subgid: str) -> list[str]:
    users = [
        f"{name} has uid {uid}: sudo usermod --uid <a uid under {UID_FLOOR}> {name}"
        for name, uid in PASSWD_ROW.findall(passwd)
        if UID_FLOOR <= int(uid) < UID_END
    ]
    return [*users, *_moves(SUBUID, subuid), *_moves(SUBGID, subgid)]


def reserved(text: str) -> bool:
    return ROW in text.splitlines()


def reserve(box: Box) -> None:
    flags: list[str] = []
    for path, flag in ((SUBUID, "--add-subuids"), (SUBGID, "--add-subgids")):
        if not reserved(read(box, path)):
            box.at(path).touch()
            flags += [flag, f"{UID_FLOOR}-{LAST}"]
    if flags:
        box.run(("usermod", *flags, "hostbox"))
