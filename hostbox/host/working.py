"""The copies an install or upgrade checks and unpacks a release from: a folder of
its own beside where the unpack goes, by a name only hostbox gives, locked for the
run's life. The kernel drops the lock when the process ends, however it ends, so
the next run removes a folder no one holds, and never one a live run holds."""

import fcntl
import os
import re
import shutil
import signal
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from uuid import uuid4

from hostbox.host.box import Box
from hostbox.host.plan import Refused

PLACE = "/opt"
NAME = re.compile(r"\.hostbox-release\.[0-9a-f]{32}")
ENDINGS = (signal.SIGHUP, signal.SIGTERM)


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
    found = [size_of(path) for path, _ in unheld(box)]
    if not found:
        return ""
    folders = "a folder" if len(found) == 1 else f"{len(found)} folders"
    return (
        f"an install or upgrade that was killed left {folders} of release copies in "
        f"{box.at(PLACE)}, {sum(found) // 2**20} MiB: the next install, upgrade, "
        "rollback, or uninstall removes them"
    )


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
