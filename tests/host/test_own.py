import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager
from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, release_at, tree

from hostbox.host import install as host
from hostbox.host.install import Options
from hostbox.host.plan import Refused
from hostbox.host.units import MARK

HOLDS = """
import sqlite3, sys
data = sqlite3.connect(sys.argv[1], isolation_level=None)
data.execute("UPDATE meta SET install_id = ?", (sys.argv[2],))
print(flush=True)
sys.stdin.read()
"""
HOME = "opt/hostbox/0.1.0"
DATA = "var/lib/hostbox"
KINDS = ("file", "folder", "link out")
PLACES = (
    "usr/local/bin/hostbox", "usr/local/bin/.hostbox.new", "opt/hostbox", HOME,
    "etc/systemd/system/hostboxd.service", "etc/systemd/system/hostbox.slice",
    "etc/sysctl.d/90-hostbox.conf", "etc/hostbox", "etc/hostbox/config.toml",
    "etc/hostbox/firewall.nft", "etc/hostbox/token", "etc/hostbox/install_id",
    DATA, f"{DATA}/hostbox.sqlite3", f"{DATA}/upgrading.json",
    f"{DATA}/applying.json", f"{DATA}/backup",
    f"{DATA}/backup/0.1.0.sqlite3", f"{DATA}/backup/.0.1.0.json",
    f"{DATA}/templates", f"{DATA}/templates/base",
    f"{DATA}/templates/base/aaaaaaaaaaaa",
)  # fmt: skip
TEMPORARIES = (
    "etc/systemd/system/.hostboxd.service.new", "etc/systemd/system/.hostbox.slice.new",
    "etc/sysctl.d/.90-hostbox.conf.new", "etc/hostbox/.config.toml.new",
    "etc/hostbox/.firewall.nft.new", "etc/hostbox/.token.new",
    "etc/hostbox/.install_id.new", f"{DATA}/.upgrading.json.new",
    f"{DATA}/.applying.json.new", f"{DATA}/backup/..0.1.0.json.new",
    f"{DATA}/templates/base/.aaaaaaaaaaaa.new",
)  # fmt: skip
BELOW_A_HOME = ("python", "python/bin", "bin", "bin/hostbox", "release", "unpacked")
MATRIX = [
    *((place, kind) for place in PLACES for kind in KINDS),
    # No "file" kind: SQLite owns -wal and -shm, and a proven database proves them.
    (f"{DATA}/hostbox.sqlite3-wal", "folder"),
    (f"{DATA}/hostbox.sqlite3-wal", "link out"),
    (f"{DATA}/hostbox.sqlite3-shm", "folder"),
    (f"{DATA}/hostbox.sqlite3-shm", "link out"),
    *((f"{HOME}/{place}", "link out") for place in BELOW_A_HOME),
    # No "file" kind: a plain file there is what a killed write leaves.
    *((place, kind) for place in TEMPORARIES for kind in ("folder", "link out")),
]
OPERATIONS = {
    "install": lambda box, old, new: host.install(box, old, FACTS),
    "adopt": lambda box, old, new: host.install(box, old, FACTS, Options(adopt=True)),
    "upgrade": lambda box, old, new: host.upgrade(box, new, FACTS),
    "resize": lambda box, old, new: host.resize(box, FACTS, lambda *_: True),
    "template": lambda box, old, new: host.add_named_template(box, "base"),
    "rollback": lambda box, old, new: host.rollback(box),
    "uninstall": lambda box, old, new: host.uninstall(box, nothing, "host"),
    "purge": lambda box, old, new: host.uninstall(box, nothing, "host", True, "host"),
}


def nothing():
    pass


def clear(path):
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def plant(root, place, kind):
    path, theirs = root / place, root / "theirs"
    theirs.mkdir(exist_ok=True)
    (theirs / "data").write_text("foreign data")
    clear(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if kind == "file":
        path.write_text("foreign data")
    elif kind == "folder":
        path.mkdir()
        (path / "data").write_text("foreign data")
    else:
        path.symlink_to(theirs)


@pytest.fixture
def newer(tmp_path):
    return release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")


@contextmanager
def writer(database, install_id):
    argv = [sys.executable, "-c", HOLDS, str(database), install_id]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as held:
        held.stdout.readline()
        yield held


def refused_untouched(machine, operation, *given):
    before, machine.calls = tree(machine.root), []
    with pytest.raises(Refused):
        OPERATIONS[operation](*given)
    assert tree(machine.root) == before and machine.changing() == []


@pytest.mark.parametrize("operation", OPERATIONS)
@pytest.mark.parametrize(("place", "kind"), MATRIX)
def test_an_install_refuses_what_it_cannot_prove_it_made(
    box, machine, release, newer, operation, place, kind
):
    host.install(box, release, FACTS)
    if operation == "rollback":
        host.upgrade(box, newer, FACTS)
    plant(machine.root, place, kind)
    refused_untouched(machine, operation, box, release, newer)


@pytest.mark.parametrize("operation", ["install", "adopt", "uninstall", "purge"])
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("place", PLACES)
def test_a_new_host_refuses_what_it_cannot_prove_it_made(
    box, machine, release, operation, place, kind
):
    plant(machine.root, place, kind)
    refused_untouched(machine, operation, box, release, None)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("part", ["python", "release"])
def test_a_repair_refuses_what_the_release_does_not_put_in_a_home(
    box, machine, release, part, kind
):
    host.install(box, release, FACTS)
    (machine.root / HOME / "unpacked").unlink()
    plant(machine.root, f"{HOME}/{part}", kind)
    refused_untouched(machine, "install", box, release, None)
    assert (machine.root / "theirs/data").read_text() == "foreign data"


def test_a_repair_finishes_a_copy_that_holds_the_releases_links(box, machine, release):
    (release.folder / "python/python3.13").touch()
    (release.folder / "python/python3").symlink_to("python3.13")
    host.install(box, release, FACTS)
    (machine.root / HOME / "unpacked").unlink()
    host.install(box, release, FACTS)
    assert (machine.root / HOME / "python/python3").readlink().name == "python3.13"


@pytest.mark.parametrize("operation", [o for o in OPERATIONS if o != "adopt"])
def test_another_installs_database_is_refused_on_every_run(
    box, machine, release, newer, operation
):
    host.install(box, release, FACTS)
    if operation == "rollback":
        host.upgrade(box, newer, FACTS)
    database = machine.root / DATA / "hostbox.sqlite3"
    database.unlink()
    host.seed(database, "another-install")
    refused_untouched(machine, operation, box, release, newer)


@pytest.mark.parametrize("new", [False, True])
def test_adopting_takes_the_databases_identity(box, machine, release, newer, new):
    host.install(box, release, FACTS)
    database = machine.root / DATA / "hostbox.sqlite3"
    database.unlink()
    host.seed(database, "1b4e28ba-2fa1-41d2-883f-0016d3cca427")
    host.install(box, newer if new else release, FACTS, Options(adopt=True))
    recorded = (machine.root / "etc/hostbox/install_id").read_text().strip()
    assert recorded == host.database_id(database)


@pytest.mark.parametrize("operation", [o for o in OPERATIONS if o != "adopt"])
def test_an_identity_committed_only_to_the_wal_counts(
    box, machine, release, newer, operation
):
    other = "1b4e28ba-2fa1-41d2-883f-0016d3cca427"
    host.install(box, release, FACTS)
    if operation == "rollback":
        host.upgrade(box, newer, FACTS)
    database = machine.root / DATA / "hostbox.sqlite3"
    with writer(database, other):
        assert host.database_id(database) == other
        refused_untouched(machine, operation, box, release, newer)


@pytest.mark.parametrize("left", [False, True])
def test_a_checkpoint_between_two_copies_loses_no_commit(
    box, machine, release, tmp_path, monkeypatch, left
):
    host.install(box, release, FACTS)
    database, copy = machine.root / DATA / "hostbox.sqlite3", tmp_path / "left.sqlite3"
    copying = shutil.copyfile

    def checkpointing(source, twin):
        copying(source, twin)
        with closing(sqlite3.connect(copy if left else database)) as data:
            data.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()

    with writer(database, "another-install"):
        if left:
            copying(database, copy)
            copying(f"{database}-wal", f"{copy}-wal")
        monkeypatch.setattr(shutil, "copyfile", checkpointing)
        assert host.database_id(copy if left else database) == "another-install"


def test_a_proven_database_proves_its_sqlite_sidecars(box, machine, release, newer):
    host.install(box, release, FACTS)
    host.upgrade(box, newer, FACTS)
    shm = machine.root / DATA / "hostbox.sqlite3-shm"
    shm.write_text("foreign data")
    before = tree(machine.root)
    assert host.database_id(shm.with_name("hostbox.sqlite3"))
    assert tree(machine.root) == before
    host.rollback(box)
    assert not shm.exists()


def crashed(tmp_path, left):
    """A store whose WAL holds `new`, committed by a writer killed before it closed."""
    database, shm = tmp_path / "hostbox.sqlite3", tmp_path / "hostbox.sqlite3-shm"
    host.seed(database, "old")
    if left != "no WAL":
        with writer(database, "new") as held:
            held.kill()
        shm.unlink()
        "folder" in left and shm.mkdir()
    return database


@pytest.mark.parametrize("left", ["no WAL", "no -shm", "folder", "folder, removed"])
def test_a_crashed_writers_commits_are_read_and_no_file_changes(tmp_path, left):
    database, before = crashed(tmp_path, left), tree(tmp_path)
    if left == "folder, removed":
        host.database_id(database)
        Path(f"{database}-shm").rmdir()
    assert host.database_id(database) == ("old" if left == "no WAL" else "new")
    assert tree(tmp_path) == before


def test_a_writer_that_crashes_as_the_read_begins_keeps_its_wal(tmp_path, monkeypatch):
    # Review: with no WAL seen, a writer that committed and crashed before the read
    # took its lock had its WAL folded in and removed by the read's close.
    database, seen = tmp_path / "hostbox.sqlite3", {}
    host.seed(database, "old")
    connect = sqlite3.connect

    class Late(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql == "BEGIN" and not seen:
                with writer(database, "new") as held:
                    held.kill()
                seen.update(tree(tmp_path))
            return super().execute(sql, *args)

    late = lambda *a, **k: connect(*a, **k, factory=Late)  # noqa: E731
    monkeypatch.setattr(sqlite3, "connect", late)
    assert host.database_id(database) == "new"
    assert seen and tree(tmp_path) == seen


@pytest.mark.parametrize("kind", ["folder", "link"])
def test_a_wal_that_is_not_a_file_is_refused(tmp_path, kind):
    """Its commits are the store's truth, so the main file alone is not read."""
    wal = Path(f"{(database := crashed(tmp_path, 'no -shm'))}-wal")
    wal.unlink()
    wal.mkdir() if kind == "folder" else wal.symlink_to(tmp_path / "gone")
    before = tree(tmp_path)
    with pytest.raises(sqlite3.OperationalError, match="-wal is not a file"):
        host.snapshot(database).__enter__()
    assert tree(tmp_path) == before and (wal.is_dir() or wal.is_symlink())


def test_a_rollback_takes_the_exec_ids_an_older_release_cannot_prove(
    box, machine, release, newer
):
    host.install(box, release, FACTS)
    host.upgrade(box, newer, FACTS)
    execs = machine.root / "run/hostbox/execs"
    execs.mkdir(parents=True)
    (execs / "ex_01jc0000000000000000000000").write_text("dd2741316be63b22" * 4)
    host.rollback(box)
    assert not execs.exists()
    assert (machine.root / "run/hostbox").is_dir()


def test_a_rollback_to_a_release_that_proves_the_exec_ids_keeps_them(
    box, machine, release, newer
):
    """Its hostboxd ends the commands they name, on the engine's word."""
    host.install(box, release, FACTS)
    host.upgrade(box, newer, FACTS)
    module = "lib/python3.13/site-packages/hostbox/host/own.py"
    code = machine.root / "opt/hostbox" / release.version / module
    code.parent.mkdir(parents=True)
    code.write_text("def kept_execs(box, path): ...\n")
    kept = machine.root / "run/hostbox/execs/ex_01jc0000000000000000000000"
    kept.parent.mkdir(parents=True)
    kept.write_text("dd2741316be63b22" * 4)
    host.rollback(box)
    assert kept.read_text() == "dd2741316be63b22" * 4


def test_uninstall_with_no_installation_stops_and_deletes_nothing(box, machine):
    unit = machine.root / "etc/systemd/system/hostboxd.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f"{MARK}a copy from another machine")

    def stops():
        raise AssertionError("a machine was stopped")

    before = tree(machine.root)
    with pytest.raises(Refused, match="not installed"):
        host.uninstall(box, stops, "host")
    assert tree(machine.root) == before and machine.calls == []


def test_uninstall_stops_only_what_it_finds_of_its_own(box, machine, release):
    host.install(box, release, FACTS)
    host.uninstall(box, nothing, "host")
    machine.calls = []
    host.uninstall(box, nothing, "host")
    stops = [call for call in machine.calls if {"stop", "disable", "nft"} & set(call)]
    assert stops == []


def serve(https=True, **ports):
    web = {f"b:{p[1:]}": {"Handlers": {"/": {"Proxy": v}}} for p, v in ports.items()}
    return json.dumps({"Web": web, "TCP": {p[1:]: {"HTTPS": https} for p in ports}})


HOSTBOXD, THEIRS = "http://127.0.0.1:8817", "http://127.0.0.1:9000"
SHARED = {
    "TCP": {"443": {"HTTPS": True}},
    "Web": {
        "box.tail.ts.net:443": {
            "Handlers": {"/": {"Proxy": HOSTBOXD}, "/foreign/": {"Proxy": THEIRS}}
        }
    },
}


@pytest.mark.parametrize(
    ("said", "off"),
    [
        (serve(p443=HOSTBOXD), [("--https=443", "--set-path=/")]),
        (serve(p443=THEIRS, p8443=HOSTBOXD), [("--https=8443", "--set-path=/")]),
        (json.dumps(SHARED), [("--https=443", "--set-path=/")]),
        (serve(p443=THEIRS), []),
        (serve(False, p80=HOSTBOXD), []),
        ("not json", []),
    ],
)
def test_uninstall_turns_off_only_the_port_that_reaches_hostboxd(
    box, machine, release, capsys, said, off
):
    host.install(box, release, FACTS)
    with (machine.root / "etc/hostbox/config.toml").open("a") as file:
        file.write('\n[server]\nallowed_hosts = ["box.tail.ts.net"]\n')

    def tailnet(argv):
        machine(argv)
        return said if tuple(argv[:3]) == ("tailscale", "serve", "status") else ""

    host.uninstall(replace(box, run=tailnet), nothing, "host")
    assert [call[2:-1] for call in machine.calls if call[-1:] == ("off",)] == off
    assert ("reaches hostboxd" in capsys.readouterr().out) == (not off)
