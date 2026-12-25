import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from functools import partial

import pytest
from install_fakes import FACTS, vm_release_at
from test_store import MACHINE as ROW
from test_store import NOW

from hostbox.domain import types as t
from hostbox.host import boot
from hostbox.host import install as host
from hostbox.host.release import sha256
from hostbox.store.store import Store

BARE = replace(FACTS, docker_version="", quota_mount=False, data_mounted=False)
MACHINE, SNAPSHOT, DELETED, NOTHING = ("1" * 64, "2" * 64, "3" * 64, "4" * 64)
UNREAD = "Disks and snapshots made since the upgrade stay"  # it could not read which


@pytest.fixture
def templates(box, machine, tmp_path, monkeypatch):
    """A Firecracker install with three rootfs versions besides its own, and a
    database where a stopped machine names one, a snapshot one, and a deleted
    machine the third."""
    monkeypatch.setattr(boot, "failure", lambda release: None)
    host.install(box, vm_release_at(tmp_path / "old"), BARE)
    folder = machine.root / "var/lib/hostbox/templates"
    for digest in (MACHINE, SNAPSHOT, DELETED, NOTHING):
        (folder / f"base-{digest}.ext4").write_bytes(b"x" * 2**21)
    (folder / "vmlinux-6.1.100").write_bytes(b"an older kernel")
    # Whole rows: a rollback that cannot read them waits out SQLite's busy timeouts.
    with closing(Store(folder.parent / "hostbox.sqlite3")) as store:
        with store.transaction() as tx:
            for id, digest, state in (
                ("m_stopped", MACHINE, "stopped"), ("m_deleted", DELETED, "deleted"),
            ):  # fmt: skip
                row = dict(id=id, name=id[2:], template_version=digest[:12])
                tx.insert_machine(t.Machine(**ROW | row | dict(state=state)))
            tx.insert_snapshot(t.Snapshot(
                id="sn_kept", name="kept", machine_id="m_stopped", template_id="base",
                template_version=SNAPSHOT[:12], disk_gib=1, size_bytes=1,
                state=t.SnapshotState.READY, created_at=NOW,
            ))  # fmt: skip
    return folder


@pytest.fixture
def newer(tmp_path):
    return vm_release_at(tmp_path / "newer", version="0.2.0", rootfs=b"newer")


def names(folder):
    return {path.name for path in folder.iterdir() if path.is_file()}


def rootfs(release):
    return f"base-{sha256(release.folder / 'templates/base.ext4')}.ext4"


def test_a_rootfs_a_machine_or_a_snapshot_names_outlives_the_upgrade(
    box, templates, newer
):
    host.upgrade(box, newer, FACTS)
    assert {f"base-{MACHINE}.ext4", f"base-{SNAPSHOT}.ext4"} <= names(templates)


def test_the_rootfs_and_kernel_a_rollback_returns_to_are_kept(
    box, templates, newer, tmp_path, capsys
):
    old = rootfs(vm_release_at(tmp_path / "again"))
    host.upgrade(box, newer, FACTS)
    assert {old, rootfs(newer), "vmlinux-6.1.188"} <= names(templates)
    assert host.rollback(box) == "0.1.0"
    assert old in names(templates)
    assert UNREAD not in capsys.readouterr().out


def test_a_rollback_returns_to_the_old_root_though_the_database_cannot_be_read(
    box, templates, newer, tmp_path, monkeypatch, capsys
):
    """A machines table with no ids: the rollback reads it, fails, and goes on. The
    read that failed can hold its lock, so SQLite is told not to wait for it."""
    old = rootfs(vm_release_at(tmp_path / "again"))
    host.upgrade(box, newer, FACTS)
    with closing(sqlite3.connect(templates.parent / "hostbox.sqlite3")) as data, data:
        data.execute("DROP TABLE machines")
        data.execute("CREATE TABLE machines (template_id, template_version, state)")
        data.execute("INSERT INTO machines VALUES ('base', '1', 'stopped')")
    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, timeout=0))
    assert host.rollback(box) == "0.1.0"
    assert UNREAD in capsys.readouterr().out
    assert newest(templates) == old
    with closing(sqlite3.connect(templates.parent / "hostbox.sqlite3")) as restored:
        assert set(restored.execute("SELECT id FROM machines")) == {
            ("m_stopped",), ("m_deleted",)
        }


def test_an_upgrade_removes_what_nothing_names_and_says_how_much(
    box, templates, newer, capsys
):
    host.upgrade(box, newer, FACTS)
    gone = {f"base-{DELETED}.ext4", f"base-{NOTHING}.ext4", "vmlinux-6.1.100"}
    assert not gone & names(templates)
    said = capsys.readouterr().out
    assert f"base {DELETED[:12]} (2 MiB)" in said
    assert f"base {NOTHING[:12]} (2 MiB)" in said
    assert "vmlinux-6.1.100" in said
    assert "gave back 4 MiB" in said


def test_a_file_a_running_guest_still_links_gives_nothing_back_yet(
    box, templates, newer, capsys, tmp_path
):
    (tmp_path / "jail").hardlink_to(templates / f"base-{NOTHING}.ext4")
    host.upgrade(box, newer, FACTS)
    assert "gave back 2 MiB" in capsys.readouterr().out


class Killed(BaseException):
    pass


def test_an_upgrade_killed_while_it_removes_removes_the_rest_when_run_again(
    box, templates, newer, monkeypatch
):
    real = host.remove

    def dying(box, path):
        real(box, path)
        if path.endswith(".ext4"):
            raise Killed

    monkeypatch.setattr(host, "remove", dying)
    with pytest.raises(Killed):
        host.upgrade(box, newer, FACTS)
    monkeypatch.setattr(host, "remove", real)
    assert len({f"base-{DELETED}.ext4", f"base-{NOTHING}.ext4"} & names(templates)) == 1
    host.upgrade(box, newer, FACTS)
    assert host.installed_version(box) == "0.2.0"
    assert f"base-{NOTHING}.ext4" not in names(templates)
    assert {f"base-{MACHINE}.ext4", f"base-{SNAPSHOT}.ext4"} <= names(templates)


def test_a_built_root_outlives_an_upgrade_and_a_rollback(box, templates, newer):
    built = {f"dev-{NOTHING}.ext4", f"desktop-{DELETED}.ext4"}
    for name in built:
        (templates / name).write_bytes(b"x" * 2**20)
    host.upgrade(box, newer, FACTS)
    assert built <= names(templates)
    assert host.rollback(box) == "0.1.0"
    assert built <= names(templates)


def newest(folder):
    """The base root a create gets on Firecracker: the runtime lists them by mtime."""
    return max(folder.glob("base-*.ext4"), key=lambda path: path.stat().st_mtime).name


def test_a_rollback_gives_a_create_the_old_releases_root_again(
    box, templates, newer, tmp_path
):
    old = rootfs(vm_release_at(tmp_path / "again"))
    host.upgrade(box, newer, FACTS)
    assert newest(templates) == rootfs(newer)
    assert host.rollback(box) == "0.1.0"
    assert newest(templates) == old


def test_an_upgrade_again_after_a_rollback_gives_a_create_its_root_again(
    box, templates, newer
):
    host.upgrade(box, newer, FACTS)
    host.rollback(box)
    host.upgrade(box, newer, FACTS)
    assert newest(templates) == rootfs(newer)


def test_an_upgrade_that_stops_gives_the_old_version_its_root_again(
    box, templates, newer, tmp_path, monkeypatch
):
    old = rootfs(vm_release_at(tmp_path / "again"))

    def torn(*_):
        raise sqlite3.DatabaseError("file is not a database")

    monkeypatch.setattr(host, "migrate", torn)
    with pytest.raises(host.Failed, match="0.1.0 still runs"):
        host.upgrade(box, newer, FACTS)
    assert newest(templates) == old


def test_a_rollback_gives_the_old_root_though_the_newer_one_is_dated_ahead(
    box, templates, newer, tmp_path
):
    """A clock set back since the upgrade leaves the newer release's files dated in
    the future: now is not after them."""
    old = rootfs(vm_release_at(tmp_path / "again"))
    host.upgrade(box, newer, FACTS)
    ahead = (templates / rootfs(newer)).stat().st_mtime + 3600
    os.utime(templates / rootfs(newer), (ahead, ahead))
    assert host.rollback(box) == "0.1.0"
    assert newest(templates) == old
    assert (templates / old).stat().st_mtime >= ahead + 1


def booted(folder):
    """The kernel the runtime boots: the newest by mtime."""
    return max(folder.glob("vmlinux-*"), key=lambda path: path.stat().st_mtime)


def test_a_rollback_boots_the_old_kernel_though_the_newer_names_its_version_alike(
    box, templates, tmp_path
):
    """Two builds of one kernel version: the release before keeps its own through the
    upgrade, a rollback boots it, and the upgrade again boots the newer one."""
    newer = vm_release_at(tmp_path / "newer", "0.2.0", b"newer", kernel=b"rebuilt")
    host.upgrade(box, newer, FACTS)
    assert booted(templates).read_bytes() == b"rebuilt"
    assert (templates / "vmlinux-6.1.188").read_bytes() == b"kernel"
    host.rollback(box)
    assert booted(templates).read_bytes() == b"kernel"
    host.upgrade(box, newer, FACTS)
    assert booted(templates).read_bytes() == b"rebuilt"
    newest = vm_release_at(tmp_path / "newest", "0.3.0", b"newest", kernel=b"newest")
    host.upgrade(box, newest, FACTS)
    assert booted(templates).read_bytes() == b"newest"
    kept = {path.read_bytes() for path in templates.glob("vmlinux-*")}
    assert kept == {b"rebuilt", b"newest"}
