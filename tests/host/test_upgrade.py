import shutil
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at, spoil_opt, tree

from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.install import Options
from hostbox.host.plan import Refused
from hostbox.host.uids import ROW
from hostbox.lock import hold
from hostbox.store.store import SCHEMA_VERSION, Store

NEW_SCHEMA = SCHEMA_VERSION + 1
GOOD = {SCHEMA_VERSION: ("CREATE TABLE added (a INTEGER)",)}
BAD = {SCHEMA_VERSION: ("CREATE TABLE added (a INTEGER)", "INSERT INTO a VALUES (1)")}


@pytest.fixture
def newer(tmp_path):
    return release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")


@pytest.fixture
def installed(box, machine, release):
    host.install(box, release, FACTS)
    return machine.root / "var/lib/hostbox/hostbox.sqlite3"


def rows(path, sql):
    with closing(sqlite3.connect(path)) as database:
        return database.execute(sql).fetchall()


def schema(path):
    return rows(path, "SELECT schema_version FROM meta")[0][0]


def version(box):
    return host.installed_version(box)


def test_upgrade_backs_up_the_database_first(box, machine, installed, newer):
    seen = {}

    def spying(argv):
        if tuple(argv) == ("systemctl", "stop", "hostboxd"):
            seen["backup at stop"] = backup.exists()
        return machine(argv)

    backup = machine.root / "var/lib/hostbox/backup/0.1.0.sqlite3"
    host.upgrade(replace(box, run=spying), newer, FACTS, NEW_SCHEMA, GOOD)
    assert seen == {"backup at stop": False}
    assert schema(backup) == SCHEMA_VERSION and schema(installed) == NEW_SCHEMA
    assert rows(backup, "PRAGMA integrity_check") == [("ok",)]
    assert rows(installed, "SELECT name FROM sqlite_master WHERE name = 'added'")
    assert version(box) == "0.2.0" and machine.running


def test_upgrade_backup_has_rows_that_are_only_in_the_wal(
    box, machine, installed, newer, tmp_path
):
    writer = sqlite3.connect(installed, isolation_level=None)
    writer.execute("PRAGMA journal_mode = WAL")
    writer.execute("PRAGMA wal_autocheckpoint = 0")
    writer.execute("CREATE TABLE wal_only (a TEXT)")
    writer.execute("INSERT INTO wal_only VALUES ('acknowledged')")
    copied = tmp_path / "copied.sqlite3"
    shutil.copy(installed, copied)
    assert not rows(copied, "SELECT 1 FROM sqlite_master WHERE name = 'wal_only'")
    host.upgrade(box, newer, FACTS)
    writer.close()
    backup = machine.root / "var/lib/hostbox/backup/0.1.0.sqlite3"
    assert rows(backup, "SELECT a FROM wal_only") == [("acknowledged",)]


def test_upgrade_never_touches_the_database_while_hostboxd_runs(
    box, machine, installed, newer
):
    pid_file = machine.root / "run/hostbox/hostboxd.pid"
    pid_file.parent.mkdir(parents=True)
    held = hold(pid_file)
    before = installed.read_bytes()
    with pytest.raises(Failed, match="still runs"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert installed.read_bytes() == before
    assert not (machine.root / "var/lib/hostbox/backup").exists()
    assert version(box) == "0.1.0"
    assert held is not None


def test_failed_migration_leaves_the_old_version_and_schema(
    box, machine, installed, newer
):
    machine.calls = []
    with pytest.raises(Failed, match="0.1.0 still runs"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, BAD)
    assert schema(installed) == SCHEMA_VERSION and version(box) == "0.1.0"
    assert not rows(installed, "SELECT 1 FROM sqlite_master WHERE name = 'added'")
    assert ("systemctl", "start", "hostboxd") in machine.calls


def hostboxd_never_answers():
    raise Failed("no answer")


@pytest.fixture
def interrupted(box, machine, installed, newer):
    with pytest.raises(Failed, match="--rollback"):
        host.upgrade(
            replace(box, ready=hostboxd_never_answers), newer, FACTS, NEW_SCHEMA, GOOD
        )
    assert version(box) == "0.2.0"
    return machine.root / "var/lib/hostbox/backup/0.1.0.sqlite3"


def test_an_upgrade_that_died_after_the_migration_finishes(
    box, machine, installed, newer, interrupted
):
    assert schema(interrupted) == SCHEMA_VERSION
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert schema(interrupted) == SCHEMA_VERSION and schema(installed) == NEW_SCHEMA
    assert version(box) == "0.2.0" and machine.running
    assert ("docker", "rmi", "aaaaaaaaaaaa") in machine.calls
    with pytest.raises(Refused, match="0.2.0 is installed"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)


def test_the_installer_finishes_an_interrupted_upgrade(
    box, machine, installed, newer, interrupted
):
    machine.calls = []
    host.install(box, newer, FACTS)
    assert ("docker", "rmi", "aaaaaaaaaaaa") in machine.calls


def test_a_retry_keeps_the_backup_from_before_the_upgrade(
    box, installed, newer, interrupted
):
    with closing(sqlite3.connect(installed)) as database, database:
        database.execute("CREATE TABLE written_by_the_new_version (a INTEGER)")
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    tables = "SELECT 1 FROM sqlite_master WHERE name = 'written_by_the_new_version'"
    assert not rows(interrupted, tables)


def test_an_unfinished_upgrade_blocks_a_different_release(
    box, installed, newer, interrupted
):
    third = release_at(newer.folder.parent / "third", "0.3.0", "cccccccccccc", b"3")
    with pytest.raises(Refused, match="upgrade to 0.2.0"):
        host.upgrade(box, third, FACTS)


@pytest.mark.parametrize("link_moved", [True, False])
def test_rollback_ends_an_interrupted_upgrade(
    box, machine, installed, newer, interrupted, link_moved
):
    if not link_moved:
        host.point_link(box, "0.1.0")
    assert host.rollback(box) == "0.1.0"
    assert version(box) == "0.1.0" and schema(installed) == SCHEMA_VERSION
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert version(box) == "0.2.0"


def test_a_required_vm_refuses_an_upgrade_before_it_changes_anything(
    box, machine, installed, newer
):
    before, machine.calls = tree(machine.root), []
    with pytest.raises(Refused, match="Docker only"):
        host.install(box, newer, FACTS, Options(require_vm=True))
    assert tree(machine.root) == before and machine.calls == []


def test_an_upgrade_keeps_the_runtime_that_was_asked_for(box, installed, newer):
    asked = Options(runtime="docker")
    done = host.install(box, newer, FACTS, asked)
    wall = host.wall_for(FACTS, asked)
    assert done.statement == host.isolation(wall, False, True)["statement"]


def direct_upgrade(monkeypatch, box, facts):
    monkeypatch.setattr("hostbox.cli.host.as_root", lambda: None)
    monkeypatch.setattr("hostbox.cli.host.target", lambda: box)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: facts)
    children = []
    monkeypatch.setattr("subprocess.call", lambda argv: children.append(argv) or 0)
    return children


def test_a_direct_upgrade_probes_before_it_unpacks(
    box, machine, installed, newer, monkeypatch, capsys
):
    bad = replace(FACTS, cgroup_controllers=frozenset())
    children = direct_upgrade(monkeypatch, box, bad)
    before, machine.calls = tree(machine.root), []
    assert main(["host", "upgrade", "--from", str(newer.folder)]) == 1
    assert "cgroup v2" in capsys.readouterr().err
    assert tree(machine.root) == before
    assert machine.calls == [] and children == []


def test_a_direct_upgrade_hands_over_after_the_checks(
    box, machine, installed, newer, monkeypatch
):
    children = direct_upgrade(monkeypatch, box, FACTS)
    assert main(["host", "upgrade", "--from", str(newer.folder)]) == 0
    assert (machine.root / "opt/hostbox/0.2.0/unpacked").exists()
    assert children[0][1:3] == ("host", "upgrade")


def test_upgrade_keeps_template_versions_that_a_machine_or_snapshot_names(
    box, machine, installed, newer
):
    host.named_templates(installed)
    templates = machine.root / "var/lib/hostbox/templates/base"
    for version_name in ("named1111111", "snapped22222", "orphan333333"):
        (templates / version_name).write_text(f"{'0' * 64}\n")
    with closing(sqlite3.connect(installed)) as database, database:
        database.execute("DROP TABLE IF EXISTS machines")
        database.execute("DROP TABLE IF EXISTS snapshots")
        database.execute("CREATE TABLE machines (template_id, template_version, state)")
        database.execute("CREATE TABLE snapshots (template_id, template_version)")
        rows_in = (("base", "named1111111", "stopped"), ("base", "gone", "deleted"))
        database.executemany("INSERT INTO machines VALUES (?, ?, ?)", rows_in)
        database.execute("INSERT INTO snapshots VALUES ('base', 'snapped22222')")
    host.upgrade(box, newer, FACTS)
    assert sorted(path.name for path in templates.iterdir()) == [
        "bbbbbbbbbbbb", "named1111111", "snapped22222",
    ]  # fmt: skip
    assert ("docker", "rmi", "orphan333333") in machine.calls
    assert ("docker", "rmi", "named1111111") not in machine.calls


def test_the_real_schema_has_the_columns_a_template_check_reads(tmp_path):
    path = tmp_path / "real.sqlite3"
    Store(path).close()
    assert host.named_templates(path) == set()


def test_an_upgrade_keeps_the_previous_version_only(box, machine, installed, newer):
    host.upgrade(box, newer, FACTS)
    assert (machine.root / "opt/hostbox/0.1.0").is_dir()
    third = release_at(newer.folder.parent / "third", "0.3.0", "cccccccccccc", b"3")
    host.upgrade(box, third, FACTS)
    found = sorted(path.name for path in (machine.root / "opt/hostbox").iterdir())
    assert found == ["0.2.0", "0.3.0"]


def test_install_of_a_newer_release_is_an_upgrade(box, machine, installed, newer):
    host.install(box, newer, FACTS)
    assert version(box) == "0.2.0"
    assert (machine.root / "var/lib/hostbox/backup/0.1.0.sqlite3").is_file()


def test_rollback_restores_the_backup(box, machine, installed, newer):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert host.rollback(box) == "0.1.0"
    assert version(box) == "0.1.0" and schema(installed) == SCHEMA_VERSION
    assert machine.running


def test_an_upgrade_never_makes_a_database_that_was_not_there(
    box, machine, installed, newer
):
    installed.unlink()
    with pytest.raises(Refused, match=str(installed.parent)):
        host.upgrade(box, newer, FACTS)
    assert not installed.exists() and machine.running


def test_a_home_unpacked_before_the_mark_is_still_ours(
    box, machine, installed, newer
):
    (machine.root / "opt/hostbox/0.1.0/made-by-hostbox").unlink()
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert version(box) == "0.2.0"


def test_an_upgrade_refuses_what_it_did_not_make_in_opt(
    box, machine, installed, newer
):
    stray = machine.root / "opt/hostbox/backup"
    stray.mkdir()
    (stray / "theirs").write_text("theirs")
    machine.calls = []
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(stray)):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert tree(machine.root) == before and machine.changing() == []


SPOILED = [
    "link", "file", "empty folder", "stray file", "home is a link", "home has no mark",
]  # fmt: skip


def no_machines():
    pass


RUNS = {
    "same version": lambda box, old, new: host.install(box, old, FACTS),
    "same version, resized": lambda box, old, new: host.install(
        box, old, FACTS, Options(resize=True)
    ),
    "newer version": lambda box, old, new: host.install(box, new, FACTS),
    "direct upgrade": lambda box, old, new: host.upgrade(
        box, new, FACTS, NEW_SCHEMA, GOOD
    ),
    "uninstall": lambda box, old, new: host.uninstall(box, no_machines, "host"),
}


@pytest.mark.parametrize("kind", SPOILED)
@pytest.mark.parametrize("run", RUNS)
def test_every_run_that_writes_in_opt_refuses_what_it_did_not_make(
    box, machine, release, newer, installed, run, kind
):
    opt = spoil_opt(machine.root, kind)
    machine.calls = []
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(opt)):
        RUNS[run](box, release, newer)
    assert tree(machine.root) == before and machine.changing() == []


@pytest.mark.parametrize("kind", SPOILED)
def test_finishing_an_upgrade_refuses_what_it_did_not_make_in_opt(
    box, machine, newer, interrupted, kind
):
    opt = spoil_opt(machine.root, kind)
    machine.calls = []
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(opt)):
        host.install(box, newer, FACTS)
    assert tree(machine.root) == before and machine.changing() == []


def test_a_same_version_run_rebuilds_an_opt_hostbox_that_is_gone(
    box, machine, release, installed
):
    shutil.rmtree(machine.root / "opt/hostbox")
    host.install(box, release, FACTS)
    assert (machine.root / "opt/hostbox/0.1.0/unpacked").exists()


def test_a_same_version_run_finishes_a_home_that_died_unpacking(
    box, machine, release, installed
):
    (machine.root / "opt/hostbox/0.1.0/unpacked").unlink()
    host.install(box, release, FACTS)
    assert (machine.root / "opt/hostbox/0.1.0/unpacked").exists()


def test_rollback_runs_nothing_through_an_opt_hostbox_it_did_not_make(
    box, machine, installed, newer
):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    opt = machine.root / "opt/hostbox"
    opt.rename(machine.root / "theirs")
    opt.symlink_to(machine.root / "theirs")
    machine.calls = []
    before = tree(machine.root)
    with pytest.raises(Refused, match="no earlier"):
        host.rollback(box)
    assert tree(machine.root) == before and machine.changing() == []


def test_rollback_runs_nothing_from_a_home_it_did_not_make(
    box, machine, installed, newer, interrupted
):
    home = machine.root / "opt/hostbox/0.1.0"
    shutil.rmtree(home)
    (home / "bin").mkdir(parents=True)
    machine.calls = []
    before = tree(machine.root)
    with pytest.raises(Refused, match=str(home)):
        host.rollback(box)
    assert tree(machine.root) == before and machine.changing() == []


def test_rollback_passes_over_what_it_did_not_make_in_opt(
    box, machine, installed, newer
):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    (machine.root / "opt/hostbox/notes").write_text("theirs")
    assert host.rollback(box) == "0.1.0"
    assert (machine.root / "opt/hostbox/notes").read_text() == "theirs"


def test_rollback_needs_an_earlier_version(box, installed):
    with pytest.raises(Refused, match="no earlier"):
        host.rollback(box)


def test_an_upgrade_on_a_plain_host_writes_no_disk_pool(box, machine, installed, newer):
    plain = replace(FACTS, quota_mount=False)
    done = host.upgrade(box, newer, plain)
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert "disk_pool" not in config
    assert "target and not a limit" in done.statement


def test_an_install_from_before_the_reservation_gets_it_on_upgrade(
    box, machine, installed, newer
):
    for name in ("subuid", "subgid"):
        (machine.root / "etc" / name).unlink()
    host.upgrade(box, newer, replace(FACTS, install_id="x", port_holder="hostboxd"))
    found = [(machine.root / "etc" / name).read_text() for name in ("subuid", "subgid")]
    assert found == [f"{ROW}\n", f"{ROW}\n"]


@pytest.mark.parametrize("step", [host.install, host.upgrade])
def test_an_overlap_stops_every_run_before_it_changes_anything(
    box, machine, installed, newer, step
):
    before, machine.calls = tree(machine.root), []
    taken = replace(FACTS, install_id="x", subuid="second:165536:65536\n")
    with pytest.raises(Refused, match="Guest uids: .*second 165536 to 231071"):
        step(box, newer, taken)
    assert tree(machine.root) == before
    assert machine.changing() == []
