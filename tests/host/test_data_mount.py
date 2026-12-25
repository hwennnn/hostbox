import os
import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at, tree, unmount

from hostbox.host import install as host
from hostbox.host.plan import Refused

OWNERS = replace(FACTS, quota_mount=False, data_mounted=True)
POOL = replace(FACTS, quota_mount=False, data_mounted=False)
START = ("systemctl", "enable", "--now", "hostbox-pool.service")


def owners_disk(root):
    """A disk of the owner's own, mounted at the data folder before the install."""
    (root / "var/lib/hostbox/lost+found").mkdir(parents=True)
    info = root / "proc/self/mountinfo"
    info.parent.mkdir(parents=True)
    info.write_text("41 25 252:16 / /var/lib/hostbox rw,relatime - ext4 /dev/vdb rw\n")


def test_a_purge_empties_the_owners_mount_leaves_it_and_finishes(
    box, machine, release, capsys
):
    owners_disk(machine.root)
    host.install(box, release, OWNERS)
    (machine.root / "run/hostbox").mkdir(parents=True, exist_ok=True)
    capsys.readouterr()
    host.uninstall(box, lambda: None, "host", True, "host")
    data = machine.root / "var/lib/hostbox"
    assert [p.name for p in data.iterdir()] == ["lost+found"]
    assert not (machine.root / "etc/hostbox").exists()
    assert not (machine.root / "run/hostbox").exists()
    said = capsys.readouterr().out
    assert "/var/lib/hostbox is a mount, so it stays, emptied" in said


def test_a_file_the_purge_cannot_remove_is_named_and_the_rest_goes(
    box, machine, release, capsys
):
    owners_disk(machine.root)
    host.install(box, release, OWNERS)
    stuck = machine.root / "var/lib/hostbox/disks"
    stuck.mkdir()
    (stuck / "kept").write_text("")
    stuck.chmod(0o500)
    try:
        host.uninstall(box, lambda: None, "host", True, "host")
    finally:
        stuck.chmod(0o700)
    said = capsys.readouterr().out
    assert f"Could not remove {stuck / 'kept'}: Permission denied" in said
    assert not (machine.root / "etc/hostbox").exists()


def test_a_data_folder_another_user_owns_is_refused_before_anything_changes(
    box, machine, release, monkeypatch
):
    owners_disk(machine.root)
    before = tree(machine.root)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(Refused, match=r"^/var/lib/hostbox belongs to uid \d+, "):
        host.install(box, release, OWNERS)
    assert machine.changing() == []
    assert tree(machine.root) == before


def test_a_purge_mounts_the_pool_first_since_its_records_are_on_it(
    box, machine, release
):
    """As after an uninstall and a reboot: without the pool, the purge would find no
    record of what the install loaded, and remove the pool and the records with it."""
    host.install(box, release, POOL)
    host.uninstall(box, lambda: None, "host")
    unmount(machine.root)
    machine.calls = []
    host.uninstall(box, lambda: None, "host", True, "host")
    removed = ("docker", "rmi", "aaaaaaaaaaaa")
    assert machine.calls.index(START) < machine.calls.index(removed)


def test_a_purge_whose_pool_does_not_mount_changes_nothing(box, machine, release):
    host.install(box, release, POOL)
    unmount(machine.root)
    before, machine.calls = tree(machine.root), []
    started = lambda argv: None if tuple(argv) == START else machine(argv)  # noqa: E731
    with pytest.raises(Refused, match="^hostbox's pool is not mounted at /var/lib/"):
        host.uninstall(replace(box, run=started), lambda: None, "host", True, "host")
    assert machine.changing() == []
    assert tree(machine.root) == before


def test_a_purge_leaves_what_another_mount_under_the_data_folder_holds(
    box, machine, release, capsys
):
    """A disk the owner mounted beneath: nothing on it is hostbox's to remove."""
    owners_disk(machine.root)
    host.install(box, release, OWNERS)
    theirs = machine.root / "var/lib/hostbox/their backup/kept"
    theirs.parent.mkdir()
    theirs.write_text("theirs")
    with (machine.root / "proc/self/mountinfo").open("a") as info:
        row = "42 41 252:17 / /var/lib/hostbox/their\\040backup rw - ext4 /dev/vdc rw\n"
        info.write(row)
    host.uninstall(box, lambda: None, "host", True, "host")
    data = machine.root / "var/lib/hostbox"
    assert sorted(p.name for p in data.iterdir()) == ["lost+found", "their backup"]
    assert theirs.read_text() == "theirs"
    assert "/var/lib/hostbox/their backup is a mount, so it stays" in (
        capsys.readouterr().out
    )


def test_a_pool_that_holds_another_install_is_refused_once_the_purge_mounts_it(
    box, machine, release
):
    """What the purge mounts is checked as what was mounted already would be."""
    host.install(box, release, POOL)
    host.uninstall(box, lambda: None, "host")
    with closing(sqlite3.connect(box.at(host.DATABASE))) as db, db:
        other = "11111111-1111-1111-1111-111111111111"
        db.execute("UPDATE meta SET install_id = ?", (other,))
    unmount(machine.root)
    with pytest.raises(Refused, match="holds install"):
        host.uninstall(box, lambda: None, "host", True, "host")
    assert (machine.root / "var/lib/hostbox-pool.img").exists()


def test_an_upgrade_refuses_a_data_folder_another_user_owns(
    box, machine, release, tmp_path, monkeypatch
):
    owners_disk(machine.root)
    host.install(box, release, OWNERS)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(Refused, match=r"^/var/lib/hostbox belongs to uid \d+, "):
        host.check_upgrade(box, newer, OWNERS, host.Options())
