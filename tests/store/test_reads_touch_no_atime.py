"""A read on the event loop never waits for the disk's journal to note when the file
was last read: the database, its WAL, and each file hostbox writes durably carry
the no-atime flag, so a read leaves the file's access time where it was, on a
`relatime` mount too. Where the filesystem has no such flag, there is nothing to
check."""

import fcntl
import os
import struct
import subprocess
import sys

import pytest

from hostbox import durable
from hostbox.store.store import Store

GETFLAGS, NOATIME = 0x80086601, 0x80


def flagged(path) -> bool:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        found = fcntl.ioctl(descriptor, GETFLAGS, bytes(4))
    except OSError as error:
        pytest.skip(f"{path.parent} has no inode flags: {error}")
    finally:
        os.close(descriptor)
    return bool(struct.unpack("i", found)[0] & NOATIME)


def aged(path) -> None:
    """An access time before the last change, which `relatime` updates on a read."""
    os.utime(path, (1, path.stat().st_mtime))


@pytest.mark.skipif(sys.platform != "linux", reason="inode flags are Linux's")
def test_a_read_leaves_the_access_time_of_the_database_and_its_wal(tmp_path):
    store = Store(tmp_path / "db")
    wal = tmp_path / "db-wal"
    with store.transaction() as tx:
        tx._conn.execute("UPDATE meta SET runtime = 'fake'")
    for path in (tmp_path / "db", wal):
        aged(path)
    with store.read() as tx:
        assert tx._conn.execute("SELECT runtime FROM meta").fetchone()[0] == "fake"
    assert (tmp_path / "db").stat().st_atime == 1 and wal.stat().st_atime == 1
    assert flagged(tmp_path / "db") and flagged(wal)
    store.close()


@pytest.mark.skipif(sys.platform != "linux", reason="inode flags are Linux's")
def test_a_durable_file_is_read_without_noting_it(tmp_path):
    record = tmp_path / "record.json"
    durable.write(record, b"{}")
    aged(record)
    assert durable.read_json(record) == {}
    assert record.stat().st_atime == 1
    assert flagged(record)


def test_flagging_the_database_leaves_this_process_its_locks(tmp_path):
    """Another process's store that thought itself the last would checkpoint and
    remove the WAL from under this one as it closed."""
    first = Store(tmp_path / "db")
    other = "import sys; from pathlib import Path; from hostbox.store.store import "
    other += "Store; Store(Path(sys.argv[1])).close()"
    subprocess.run([sys.executable, "-c", other, tmp_path / "db"], check=True)
    assert (tmp_path / "db-wal").exists()
    with first.transaction() as tx:
        tx._conn.execute("UPDATE meta SET runtime = 'fake'")
    first.close()
