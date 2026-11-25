"""The copies an install or upgrade checks and unpacks a release from: a folder of
its own beside where the unpack goes, by a name only hostbox gives, locked for the
run's life. The kernel drops the lock when the process ends, however it ends, so
the next run removes a folder no one holds, and never one a live run holds."""

import fcntl
import json
import os
import re
import shutil
import signal
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from hostbox.host.box import Box
from hostbox.host.plan import Refused

PLACE = "/opt"
NAME = re.compile(r"\.hostbox-release\.[0-9a-f]{32}")
ENDINGS = (signal.SIGHUP, signal.SIGTERM)
TMP, OWNER, AGE, SHOWN = "/tmp", 0, 3600, 5
OLDER = re.compile(r"tmp[a-z0-9_]{8}")
RELEASE = r"hostbox-([0-9][0-9A-Za-z.+-]*)-linux-(?:amd64|arm64)"
SUMS = {"SHA256SUMS", "SHA256SUMS.sig"}


def opened(path: Path) -> int | None:
    """The folder, never through a link, and only one this user owns."""
    try:
        held = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        return None
    found = os.fstat(held)
    if stat.S_ISDIR(found.st_mode) and found.st_uid == os.geteuid():
        return held
    os.close(held)
    return None


def unheld(box: Box) -> Iterator[tuple[Path, int]]:
    """Each folder of a dead run, locked while the caller looks at it."""
    place = box.at(PLACE)
    names = sorted(os.listdir(place)) if place.is_dir() else ()
    for path in (place / name for name in names if NAME.fullmatch(name)):
        if (held := opened(path)) is None:
            continue
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(held)
            continue
        try:
            yield path, held
        finally:
            os.close(held)


def sweep(box: Box, needed: Path | None = None) -> None:
    """Not the folder `needed` is in: a run's own input, which the run that made it
    held until a kill took that run and its lock."""
    for path, _ in unheld(box):
        if needed is None or path not in needed.absolute().parents:
            shutil.rmtree(path, ignore_errors=True)


def left(box: Box) -> str:
    """What dead runs left, in a line, or nothing."""
    return "; ".join(filter(None, (dead_runs(box), older_left(box))))


def dead_runs(box: Box) -> str:
    found = [size_of(path) for path, _ in unheld(box)]
    if not found:
        return ""
    folders = "a folder" if len(found) == 1 else f"{len(found)} folders"
    return (
        f"an install or upgrade that was killed left {folders} of release copies in "
        f"{box.at(PLACE)}, {sum(found) // 2**20} MiB: the next install, upgrade, "
        "rollback, or uninstall removes them"
    )


def older_left(box: Box) -> str:
    if not (older := older_copies(box, time.time(), OWNER)):
        return ""
    paths = older[:SHOWN]
    folders = "a folder" if len(older) == 1 else f"{len(older)} folders"
    quoted = " ".join("'" + str(path).replace("'", "'\\''") + "'" for path in paths)
    some = f" {len(paths)} of the {len(older)}" if len(older) > len(paths) else ""
    return (
        f"an upgrade by an older release that was killed left {folders} of release "
        f"copies in {box.at(TMP)}, {sum(map(size_of, older)) // 2**20} MiB, named once "
        "untouched for an hour, since that release took no lock to tell a live run "
        "by; hostbox removes nothing in /tmp, where any tool may make a folder by "
        f"such a name: sudo rm -rf {quoted} removes{some or ' them'}"
        + (", and this line then names the rest" if some else "")
    )


def older_copies(box: Box, now: float, owner: int) -> list[Path]:
    place = box.at(TMP)
    names = sorted(os.listdir(place)) if os.access(place, os.R_OK) else ()
    paths = (place / name for name in names if OLDER.fullmatch(name))
    return [path for path in paths if older_copy(path, now, owner)]


def older_copy(path: Path, now: float, owner: int) -> bool:
    """A folder an older release's upgrade checked or unpacked a release in, by what
    it holds alone: by `lstat`, so never through a link, and only what `owner` made.
    That release took no lock, so only one nothing has touched for an hour."""
    try:
        top = os.lstat(path)
        if not stat.S_ISDIR(top.st_mode) or top.st_mode & 0o077:
            return False
        inside = {name: os.lstat(path / name) for name in os.listdir(path)}
        found = [top, *inside.values()]
        newest = max(max(entry.st_mtime, entry.st_ctime) for entry in found)
        if any(entry.st_uid != owner for entry in found) or now - newest < AGE:
            return False
        return checked(path, inside) or unpacked(path, inside)
    except (OSError, ValueError, RecursionError):
        return False


def checked(path: Path, inside: dict[str, os.stat_result]) -> bool:
    tarballs = [name for name in inside if re.fullmatch(rf"{RELEASE}\.tar\.gz", name)]
    if len(tarballs) != 1 or not {"SHA256SUMS"} <= set(inside) - {*tarballs} <= SUMS:
        return False
    if not all(stat.S_ISREG(entry.st_mode) for entry in inside.values()):
        return False
    sums = opened_file(path / "SHA256SUMS", 1 << 16).decode()
    named = any(line.split()[-1:] == tarballs for line in sums.splitlines())
    return named and opened_file(path / tarballs[0], 2) == b"\x1f\x8b"


def unpacked(path: Path, inside: dict[str, os.stat_result]) -> bool:
    (name, folder), *more = inside.items() or [("", None)]
    form = re.fullmatch(RELEASE, name)
    if more or not form or folder is None or not stat.S_ISDIR(folder.st_mode):
        return False
    found = json.loads(opened_file(path / name / "manifest.json", 1 << 20))
    if not isinstance(found, dict) or found.get("version") != form[1]:
        return False
    # All of it, since the line names the whole folder to remove.
    held = (os.path.join(top, each) for top, dirs, files in os.walk(path / name)
            for each in (*dirs, *files))  # fmt: skip
    return all(os.lstat(each).st_uid == folder.st_uid for each in held)


def opened_file(path: Path, most: int) -> bytes:
    held = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        return os.read(held, most)
    finally:
        os.close(held)


def size_of(folder: Path) -> int:
    found = 0
    for top, _, files in os.walk(folder):
        for name in files:
            with suppress(OSError):
                found += os.lstat(os.path.join(top, name)).st_size
    return found


@contextmanager
def working(box: Box, needed: Path | None = None) -> Iterator[Path]:
    sweep(box, needed)
    place = box.at(PLACE)
    while True:
        folder = place / f".hostbox-release.{uuid4().hex}"
        try:
            place.mkdir(mode=0o755, exist_ok=True)
            folder.mkdir(mode=0o700)
        except PermissionError:
            raise Refused("this takes root on this host, so try sudo") from None
        held = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        fcntl.flock(held, fcntl.LOCK_EX)
        if os.fstat(held).st_nlink:  # another run's sweep took it before the lock
            break
        os.close(held)
    try:
        with ended(folder):
            yield folder
    finally:
        shutil.rmtree(folder, ignore_errors=True)
        os.close(held)


@contextmanager
def ended(folder: Path) -> Iterator[None]:
    """A dropped session or a SIGTERM removes the copies, and then ends the run by
    the same signal, so the run stops where a kill would have stopped it."""

    def leave(number: int, _) -> None:
        shutil.rmtree(folder, ignore_errors=True)
        signal.signal(number, signal.SIG_DFL)
        os.kill(os.getpid(), number)

    before = {number: signal.signal(number, leave) for number in ENDINGS}
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)
