import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from os.path import isfile, islink
from pathlib import Path
from tempfile import TemporaryDirectory

from hostbox import durable
from hostbox.host import own
from hostbox.host.box import Box, Failed, read
from hostbox.host.own import DATABASE, INSTALL_ID, OPT, check_home, foreign, is_home
from hostbox.store import evidence


def passed(box: Box, version: str) -> bool:
    return result(box, version) == b"passed\n"


def result(box: Box, version: str) -> bytes:
    try:
        return (box.at(OPT) / version / "self-test").read_bytes()
    except OSError:
        return b"pending\n"


def ran_guest(box: Box) -> bool:
    """Read from one snapshot of the store without changing it, as own.database_id
    reads. Execs the store held when it was adopted prove nothing."""
    path, mark = box.at(DATABASE), read(box, own.ADOPTED).strip() or "0"
    if islink(path) or not path.is_file() or not mark.isdigit():
        return False
    with reading(path) as data:
        return evidence.ran_guest(data, read(box, INSTALL_ID).strip(), int(mark))


def adopting(box: Box) -> None:
    """Called before the store's install id becomes this host's, and not again on a
    rerun that finds them equal, so the mark stays the one taken at adoption."""
    with reading(box.at(DATABASE)) as data:
        own.write(box, own.ADOPTED, f"{evidence.held(data)}\n")


@contextmanager
def reading(path: Path) -> Iterator[sqlite3.Connection]:
    try:
        with snapshot(path) as data:
            yield data
    except sqlite3.Error as why:
        raise Failed(
            f"cannot read whether this host has run a guest from {path}: {why}; "
            "this is a bug in hostbox, so report this line"
        ) from why


@contextmanager
def snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    wal, shm = f"{path}-wal", f"{path}-shm"
    with TemporaryDirectory() as folder:
        place = f"{path.as_uri()}?mode=ro&readonly_shm=1"
        if not (isfile(wal) and isfile(shm)):
            place = (copy := Path(folder) / path.name).as_uri()
            # A connection opened now only moves frames out of the WAL: copy it first.
            for part, twin in ((wal, f"{copy}-wal"), (str(path), copy)):
                if isfile(part):
                    shutil.copyfile(part, twin)
        with closing(sqlite3.connect(place, uri=True)) as data:
            yield data


def save(box: Box, version: str, result: bytes) -> None:
    target = box.at(OPT) / version / "self-test"
    if not is_home(target.parent):
        raise foreign(target.parent)
    check_home(target.parent)
    durable.write(target, result)
