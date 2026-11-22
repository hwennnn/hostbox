import sqlite3
from contextlib import closing

import pytest
from install_fakes import FACTS, release_at, vm_release_at

from hostbox.host import install as host
from hostbox.host import release as unpacking
from hostbox.host.box import Failed
from hostbox.host.own import DONE_MARK
from hostbox.store.store import SCHEMA_VERSION

GOOD = {SCHEMA_VERSION: ("CREATE TABLE added (a INTEGER)",)}
PUBLISH = ["fsync file", "rename", "fsync folder"]


def test_the_unpack_is_on_disk_before_it_is_marked_and_the_link_moves(
    box, machine, release, synced
):
    home = unpacking.unpack(box, release)
    assert any("compileall" in call for call in machine.calls)
    assert synced[-4:] == ["syncfs", *PUBLISH]
    assert (home / DONE_MARK).read_text() == "0.1.0\n"
    del synced[:]
    unpacking.point_link(box, "0.1.0")
    assert synced == ["rename", "fsync folder"]


@pytest.mark.parametrize("mark", [None, b"", b"\0\0\0\0\0\0"])
def test_a_version_folder_without_a_whole_mark_is_unpacked_again(
    box, machine, release, mark
):
    home = unpacking.unpack(box, release)
    if mark is None:
        (home / DONE_MARK).unlink()
    else:
        (home / DONE_MARK).write_bytes(mark)
    torn = home / "lib/python3.13/site-packages/hostbox/torn.py"
    torn.parent.mkdir(parents=True, exist_ok=True)
    torn.touch()
    for times in (2, 0):
        machine.calls = []
        unpacking.unpack(box, release)
        assert len([call for call in machine.calls if "/uv" in call[0]]) == times
        assert not torn.exists()


def test_each_vm_file_is_on_disk_before_its_name(box, tmp_path, synced):
    vm = vm_release_at(tmp_path / "vm")
    home = unpacking.unpack(box, vm)
    del synced[:]
    unpacking.add_vm(box, home, vm)
    assert synced == PUBLISH * 4


def test_the_install_syncs_what_it_made_before_it_returns(box, release, synced):
    host.install(box, release, FACTS)
    assert synced[-1] == "syncfs"


@pytest.fixture
def upgraded(box, machine, release, tmp_path):
    host.install(box, release, FACTS)
    database = machine.root / "var/lib/hostbox/hostbox.sqlite3"
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS, SCHEMA_VERSION + 1, GOOD)
    backups = sorted(path.name for path in database.parent.glob("backup/*"))
    assert backups == [".0.1.0.json", "0.1.0.sqlite3"]
    with closing(sqlite3.connect(database)) as data, data:
        data.execute("INSERT INTO added VALUES (7)")
    return database


def tables(database):
    with closing(sqlite3.connect(database)) as data:
        return {row[0] for row in data.execute("SELECT name FROM sqlite_master")}


def test_rollback_syncs_the_copy_before_hostboxd_starts(
    box, machine, upgraded, synced
):
    def run(argv):
        synced.append(" ".join(map(str, argv)))
        return machine(argv)

    del synced[:]
    host.rollback(host.replace(box, run=run))
    copied = synced.index("rename", synced.index("systemctl stop hostboxd"))
    assert synced[copied - 1 : copied + 2] == PUBLISH
    assert copied < synced.index("systemctl enable --now hostboxd")
    assert "added" not in tables(upgraded)
    assert not upgraded.with_name(f"{upgraded.name}-wal").exists()


def test_a_cut_mid_copy_leaves_the_database_whole(box, upgraded, monkeypatch):
    real = host.os.rename

    def cut(source, target):
        if str(target) == str(upgraded):
            raise OSError("power cut")
        return real(source, target)

    monkeypatch.setattr(host.os, "rename", cut)
    with pytest.raises(OSError, match="power cut"):
        host.rollback(box)
    with closing(sqlite3.connect(upgraded)) as data:
        assert data.execute("SELECT a FROM added").fetchall() == [(7,)]
    monkeypatch.setattr(host.os, "rename", real)
    left = upgraded.with_name(".hostbox.sqlite3.cut_0001.tmp")  # what a cut leaves
    left.write_bytes(b"half a copy")
    assert host.rollback(box) == "0.1.0" and "added" not in tables(upgraded)
    assert not left.exists()


def test_a_backup_that_fails_its_check_stops_the_upgrade_first(
    box, machine, release, tmp_path, monkeypatch
):
    host.install(box, release, FACTS)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    monkeypatch.setattr(host, "checked", lambda path: "*** page 2 is never used")
    with pytest.raises(Failed, match="0.1.0 still runs.*page 2 is never used"):
        host.upgrade(box, newer, FACTS, SCHEMA_VERSION + 1, GOOD)
    backups = machine.root / "var/lib/hostbox/backup"
    assert [path.name for path in backups.iterdir()] == [".0.1.0.json"]
    assert host.installed_version(box) == "0.1.0" and machine.running
    assert not (machine.root / "var/lib/hostbox/upgrading.json").exists()
