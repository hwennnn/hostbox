import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS

from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.own import DATA, remove_tree
from hostbox.host.plan import Refused

POOL = replace(FACTS, quota_mount=False, data_mounted=False)
STOP = ("systemctl", "stop", "hostbox-pool.service")
DISABLE = ("systemctl", "disable", "--now", "hostbox-pool.service")
RESET = ("systemctl", "reset-failed", "hostbox-pool.service")
NAMES = ("hostbox", "hostbox-pool.img")
SAID = r"^hostbox's pool at /var/lib/hostbox does not unmount: .*fuser -vm /var/lib/"


def busy(machine, *held):
    """A process holds the pool: its unit's `umount -d` fails, and systemctl still
    exits 0, as systemd 255 does for a oneshot whose ExecStop fails."""

    def run(argv):
        argv = tuple(map(str, argv))
        if argv in held or argv[:2] == ("umount", "-d"):
            machine.calls.append(argv)
            if argv[0] == "umount":
                raise Failed("umount: /var/lib/hostbox: target is busy.")
            return ""
        return machine(argv)

    return run


def purge(box):
    host.uninstall(box, lambda: None, "host", True, "host")


def test_a_pool_held_open_stops_the_purge_before_anything_is_removed(
    box, machine, release
):
    host.install(box, release, POOL)
    data, image = (machine.root / "var/lib" / name for name in NAMES)
    records = sorted(p.name for p in data.iterdir())
    with pytest.raises(Refused, match=f"{SAID}.*hostboxd is stopped, and nothing is"):
        purge(replace(box, run=busy(machine, STOP, DISABLE)))
    assert image.is_file() and sorted(p.name for p in data.iterdir()) == records
    assert (machine.root / "usr/local/bin/hostbox").is_symlink()
    assert not [call for call in machine.calls if call[:2] == ("docker", "rmi")]
    assert RESET in machine.calls
    purge(box)  # once nothing holds it, the same command finishes
    assert not image.exists() and not data.exists()


def test_a_pool_held_once_the_purge_began_keeps_its_image_and_records(
    box, machine, release
):
    host.install(box, release, POOL)
    data, image = (machine.root / "var/lib" / name for name in NAMES)
    with pytest.raises(Refused, match=f"{SAID}.*its image and the records on it stay"):
        purge(replace(box, run=busy(machine, DISABLE)))
    assert image.is_file() and (data / "hostbox.sqlite3").is_file()
    assert (machine.root / "etc/systemd/system/hostbox-pool.service").is_file()
    purge(box)
    assert not image.exists() and not data.exists()


def test_hostboxs_own_pool_is_never_emptied_as_an_owners_mount(box, machine, release):
    host.install(box, release, POOL)
    with pytest.raises(Refused, match="^hostbox's pool is still mounted at /var/lib"):
        remove_tree(box, DATA)
    assert (machine.root / "var/lib/hostbox/hostbox.sqlite3").is_file()


def test_the_releases_installer_purges_what_a_plain_uninstall_kept(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, POOL)
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "as_root", lambda: None)
    monkeypatch.setattr(cli, "answers", lambda _: False)
    monkeypatch.setattr(cli.socket, "gethostname", lambda: "host")
    removes, known = host.uninstall, cli.version

    def gone(*args):  # the package's metadata goes with /opt/hostbox
        kept = removes(*args)
        monkeypatch.setattr(cli, "version", lambda _: (_ for _ in ()).throw(OSError))
        return kept

    monkeypatch.setattr(host, "uninstall", gone)
    assert main(["host", "uninstall"]) == 0
    said = capsys.readouterr().out.splitlines()[-1]
    assert said.startswith("To delete them and the disk pool: sudo sh install.sh ")
    assert said.endswith(".tar.gz --purge")
    monkeypatch.setattr(cli, "version", known)  # the venv the installer unpacks
    monkeypatch.setattr(host, "uninstall", removes)
    given = ("--from", "release.tar.gz", "--sha256", "0" * 64)
    assert main(["host", "install", *given, "--purge", "--confirm", "host"]) == 0
    assert not (machine.root / "var/lib/hostbox-pool.img").exists()
    assert not (machine.root / "var/lib/hostbox").exists()


def test_a_mount_over_the_pool_is_refused_and_never_unmounted(box, machine, release):
    """`umount` by path takes the mount on top, which here is the owner's."""
    host.install(box, release, POOL)
    with (machine.root / "proc/self/mountinfo").open("a") as info:
        info.write("77 41 8:1 / /var/lib/hostbox rw - ext4 /dev/sda1 rw\n")
    machine.calls = []
    with pytest.raises(Refused, match="^two filesystems are mounted at /var/lib/"):
        purge(box)
    assert machine.changing() == []


def test_a_purge_refuses_data_a_newer_release_wrote(box, machine, release):
    """Its records may say what this release cannot read, so it removes nothing."""
    host.install(box, release, POOL)
    with closing(sqlite3.connect(box.at(host.DATABASE))) as db, db:
        db.execute("UPDATE meta SET schema_version = schema_version + 1")
    machine.calls = []
    with pytest.raises(Refused, match="newer release"):
        purge(box)
    assert machine.changing() == []
    assert (machine.root / "var/lib/hostbox-pool.img").exists()
