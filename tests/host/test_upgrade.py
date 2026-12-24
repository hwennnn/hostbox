import json
import os
import shutil
import sqlite3
import tarfile
import tomllib
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import ANY

import pytest
from install_fakes import FACTS, release_at, spoil_opt, tree
from test_signed import keypair, sign, signers_for

from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host import own, signed
from hostbox.host.box import Failed, temporary
from hostbox.host.install import Options
from hostbox.host.own import HOST_SIGNERS, SETTINGS
from hostbox.host.plan import Refused
from hostbox.host.release import sha256, unhold
from hostbox.host.units import MARK
from hostbox.lock import hold
from hostbox.store.store import SCHEMA_VERSION, Store

ROW = "hostbox:200000:10000000"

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
    assert ("docker", "rmi", "aaaaaaaaaaaa") not in machine.calls
    with pytest.raises(Refused, match="0.2.0 is installed"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)


def test_the_installer_finishes_an_interrupted_upgrade(
    box, machine, installed, newer, interrupted
):
    machine.calls = []
    host.install(box, newer, FACTS)
    assert version(box) == "0.2.0" and machine.running
    assert not (machine.root / "var/lib/hostbox/upgrading.json").exists()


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
    with pytest.raises(Refused, match="keeps this host on Docker"):
        host.install(box, newer, FACTS, Options(require_vm=True))
    assert tree(machine.root) == before and machine.calls == []


def test_an_upgrade_keeps_the_runtime_that_was_asked_for(box, installed, newer):
    asked = Options(runtime="docker")
    done = host.install(box, newer, FACTS, asked)
    wall = host.wall_for(FACTS, asked, newer)
    assert done.statement == host.isolation(wall, False, True)["statement"]


def direct_upgrade(monkeypatch, box, facts):
    monkeypatch.setattr("hostbox.cli.host.as_root", lambda: None)
    monkeypatch.setattr("hostbox.cli.host.target", lambda: box)
    monkeypatch.setattr("hostbox.cli.host.probe", lambda: facts)
    children = []
    monkeypatch.setattr("subprocess.call", lambda argv: children.append(argv) or 0)
    return children


def packed(release):
    tarball = release.folder.with_name(f"hostbox-{release.version}.tar.gz")
    with tarfile.open(tarball, "w:gz") as archive:
        archive.add(release.folder, arcname=tarball.name.removesuffix(".tar.gz"))
    return tarball, sha256(tarball)


def test_a_direct_upgrade_probes_before_it_unpacks(
    box, machine, installed, newer, monkeypatch, capsys
):
    bad = replace(FACTS, cgroup_controllers=frozenset())
    children = direct_upgrade(monkeypatch, box, bad)
    tarball, digest = packed(newer)
    before, machine.calls = tree(machine.root), []
    assert main(["host", "upgrade", "--from", str(tarball), "--sha256", digest]) == 1
    assert "cgroup v2" in capsys.readouterr().err
    assert tree(machine.root) == before
    assert machine.calls == [] and children == []


def test_a_direct_upgrade_hands_over_after_the_checks(
    box, machine, installed, newer, monkeypatch
):
    children = direct_upgrade(monkeypatch, box, FACTS)
    tarball, digest = packed(newer)
    assert main(["host", "upgrade", "--from", str(tarball), "--sha256", digest]) == 0
    assert (machine.root / "opt/hostbox/0.2.0/unpacked").exists()
    assert children[0][1:] == ("host", "upgrade", "--from", ANY, "--sha256", digest)
    assert children[0][4] != tarball and children[0][4].name == tarball.name


@pytest.mark.parametrize("given", [[], ["--sha256", "0" * 64]])
def test_an_unverified_upgrade_changes_nothing_and_says_why(
    box, machine, installed, newer, monkeypatch, capsys, given
):
    children = direct_upgrade(monkeypatch, box, FACTS)
    tarball, _ = packed(newer)
    before, machine.calls = tree(machine.root), []
    assert main(["host", "upgrade", "--from", str(tarball), *given]) == 1
    assert ("no release key" if not given else "--sha256") in capsys.readouterr().err
    assert tree(machine.root) == before
    assert machine.calls == [] and children == []


def test_the_owners_signers_file_is_not_foreign(box, installed, newer):
    box.at(HOST_SIGNERS).write_text("# the owner's keys\n")
    host.check_upgrade(box, newer, FACTS, Options())
    host.upgrade(box, newer, FACTS)
    assert box.at(HOST_SIGNERS).read_text() == "# the owner's keys\n"


@pytest.mark.install
def test_a_key_in_the_host_file_outlives_an_upgrade(
    box, machine, installed, newer, monkeypatch, tmp_path
):
    children = direct_upgrade(monkeypatch, box, FACTS)
    monkeypatch.setattr(signed, "OWNER", os.getuid())
    key = keypair(tmp_path)
    Path(shutil.copy(signers_for(tmp_path, key), box.at(HOST_SIGNERS))).chmod(0o644)
    tarball, digest = packed(newer)
    tarball.with_name("SHA256SUMS").write_text(f"{digest}  {tarball.name}\n")
    sign(key, tarball.with_name("SHA256SUMS"))
    for running in ("0.1.0", "0.2.0"):
        packaged = shutil.copy(signed.SIGNERS, tmp_path / running)
        monkeypatch.setattr(signed, "SIGNERS", Path(packaged))
        assert main(["host", "upgrade", "--from", str(tarball)]) == 0
    assert [child[4].name for child in children] == [tarball.name] * 2


def test_upgrade_keeps_template_versions_that_a_machine_or_snapshot_names(
    box, machine, installed, newer
):
    ours = (machine.root / "etc/hostbox/install_id").read_text().strip()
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
    held = {f"hostbox-hold-{ours}-base-orphan333333", f"hostbox-hold-{ours}-base-x"}
    machine.containers |= held
    machine.owners |= dict.fromkeys(held, ours)
    machine.images |= {"named1111111", "snapped22222", "orphan333333"}
    host.upgrade(box, newer, FACTS)
    assert sorted(path.name for path in templates.iterdir()) == [
        "aaaaaaaaaaaa", "bbbbbbbbbbbb", "named1111111", "snapped22222",
    ]  # fmt: skip
    assert ("docker", "rmi", "orphan333333") in machine.calls
    assert ("docker", "rmi", "named1111111") not in machine.calls
    assert machine.containers == set()


def test_each_template_version_keeps_a_tag_of_its_own_across_the_upgrade(
    box, machine, installed, newer
):
    host.upgrade(box, newer, FACTS)
    calls = [call[:3] for call in machine.calls if call[:2] in (
        ("docker", "load"), ("docker", "tag"),
    )]  # fmt: skip
    old, new = ("docker", "tag", "aaaaaaaaaaaa"), ("docker", "tag", "bbbbbbbbbbbb")
    loaded = len(calls) - 1 - calls[::-1].index(("docker", "load", "-i"))
    assert old in calls[:loaded] and new in calls[loaded:]
    assert ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:aaaaaaaaaaaa") in (
        machine.calls
    )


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
    assert ("docker", "rmi", "aaaaaaaaaaaa") in machine.calls
    assert ("docker", "rmi", "bbbbbbbbbbbb") not in machine.calls


def test_rollback_tags_the_old_releases_template_latest_alone_again(
    box, machine, installed, newer
):
    host.upgrade(box, newer, FACTS)
    machine.calls = []
    host.rollback(box)
    latest = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:latest")
    assert latest in machine.calls
    started = ("systemctl", "enable", "--now", "hostboxd")
    assert machine.calls.index(latest) < machine.calls.index(started)
    untag = ("docker", "rmi", "hostbox-template-base:aaaaaaaaaaaa")
    assert machine.calls.index(latest) < machine.calls.index(untag)


def remove_template_before_holders(box, marker):
    """`remove_template` of a release that knows no holders, word for word."""
    version = marker.name
    box.asks("docker", "rmi", f"hostbox-template-{marker.parent.name}:{version}")
    if box.asks("docker", "image", "inspect", version):
        return box.asks("docker", "rmi", version)
    return box.asks("docker", "version")


def test_a_rollback_leaves_no_holder_to_a_release_that_knows_none(
    box, machine, installed, release, newer
):
    host.upgrade(box, newer, FACTS)
    ours = (machine.root / "etc/hostbox/install_id").read_text().strip()
    machine.containers.add(f"hostbox-hold-{ours}-shop-cccccccccccc")
    machine.owners[f"hostbox-hold-{ours}-shop-cccccccccccc"] = ours
    machine.calls = []
    host.rollback(box)
    assert machine.containers == set()
    said = [" ".join(call) for call in machine.calls]
    removed = next(i for i, call in enumerate(said) if call.startswith("docker rm "))
    stopped = said.index("systemctl stop hostboxd")  # hostboxd makes them
    assert stopped < removed < said.index("systemctl enable --now hostboxd")
    marker = machine.root / "var/lib/hostbox/templates/base/aaaaaaaaaaaa"
    assert remove_template_before_holders(box, marker)
    # A rerun with only `latest` left needs no version tag: hostboxd makes holders.
    host.install(box, release, replace(FACTS, install_id="x", port_holder="hostboxd"))
    assert not any(call[:2] == ("docker", "create") for call in machine.calls)


def test_a_failed_upgrade_leaves_no_holder_to_the_release_that_still_runs(
    box, machine, installed, newer
):
    ours = (machine.root / "etc/hostbox/install_id").read_text().strip()
    held = {f"hostbox-hold-{ours}-base-aaaaaaaaaaaa", f"hostbox-hold-{ours}-shop-c"}
    machine.containers |= held
    machine.owners |= dict.fromkeys(held, ours)
    with pytest.raises(Failed, match="0.1.0 still runs"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, BAD)
    assert machine.containers == set()
    marker = machine.root / "var/lib/hostbox/templates/base/aaaaaaaaaaaa"
    assert remove_template_before_holders(box, marker)


def test_a_failed_upgrade_gives_latest_back_to_the_version_that_still_runs(
    box, machine, installed, newer
):
    """The load moved `latest` to the new base before the migration failed."""
    machine.calls = []
    with pytest.raises(Failed, match="0.1.0 still runs"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, BAD)
    latest = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:latest")
    moved = ("docker", "tag", "bbbbbbbbbbbb", "hostbox-template-base:latest")
    started = ("systemctl", "start", "hostboxd")
    assert machine.calls.index(moved) < machine.calls.index(latest)
    assert machine.calls.index(latest) < machine.calls.index(started)


def test_an_upgrade_again_after_a_rollback_takes_latest_back(
    box, machine, installed, newer
):
    """The rollback gave `latest` to the old base, and the new one is still held, so
    nothing loads: the old base keeps a tag of its own and the new takes `latest`."""
    host.upgrade(box, newer, FACTS)
    host.rollback(box)
    machine.calls = []
    host.upgrade(box, newer, FACTS)
    old = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:aaaaaaaaaaaa")
    latest = ("docker", "tag", "bbbbbbbbbbbb", "hostbox-template-base:latest")
    assert machine.calls.index(old) < machine.calls.index(latest)
    assert not any(call[:2] == ("docker", "load") for call in machine.calls)


@pytest.mark.parametrize("step", [("docker", "load"), ("systemctl", "stop")])
def test_an_upgrade_that_fails_before_it_migrates_leaves_the_old_base_as_it_was_tagged(
    box, machine, installed, newer, step
):
    def full(argv):
        if tuple(argv[:2]) == step:
            raise Failed("no space left on device")
        return machine(argv)

    machine.calls = []
    with pytest.raises(Failed, match="no space left"):
        host.upgrade(replace(box, run=full), newer, FACTS)
    gave = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:aaaaaaaaaaaa")
    took = ("docker", "rmi", "hostbox-template-base:aaaaaaaaaaaa")
    latest = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:latest")
    assert machine.calls.index(gave) < machine.calls.index(latest)
    assert machine.calls.index(latest) < machine.calls.index(took)
    assert version(box) == "0.1.0" and machine.running


def test_an_upgrade_that_cannot_write_its_marker_gives_the_old_base_its_tags_back(
    box, machine, installed, newer, monkeypatch
):
    def full(box, path, *rest):
        if "/templates/" in path:
            raise OSError(28, "No space left on device")
        return own.write(box, path, *rest)

    monkeypatch.setattr("hostbox.host.release.write", full)
    machine.calls = []
    with pytest.raises(OSError, match="No space left"):
        host.upgrade(box, newer, FACTS)
    loaded = next(call for call in machine.calls if call[:2] == ("docker", "load"))
    latest = ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:latest")
    assert machine.calls.index(loaded) < machine.calls.index(latest)
    assert version(box) == "0.1.0" and machine.running


def test_an_upgrade_tags_no_template_the_host_never_loaded(
    box, machine, installed, tmp_path
):
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    listed = json.loads((newer.folder / "manifest.json").read_text())
    listed["templates"]["extra"] = listed["templates"]["base"] | {"version": "c" * 12}
    (newer.folder / "manifest.json").write_text(json.dumps(listed))
    machine.calls = []
    host.upgrade(box, type(newer).at(newer.folder), FACTS)
    assert not [call for call in machine.calls if "cccccccccccc" in call]
    assert version(box) == "0.2.0"


def test_a_rollback_that_cannot_retag_has_not_moved_to_the_old_version(
    box, machine, installed, newer
):
    """The old version would finish a rollback killed after the link moved, and it
    knows nothing of the tags, so the tags come first."""
    host.upgrade(box, newer, FACTS)

    def refusing(argv):
        if tuple(argv[:2]) == ("docker", "tag"):
            raise Failed("Cannot connect to the Docker daemon")
        return machine(argv)

    with pytest.raises(Failed, match="Cannot connect"):
        host.rollback(replace(box, run=refusing))
    assert version(box) == "0.2.0"
    assert host.rollback(box) == "0.1.0"
    assert ("docker", "tag", "aaaaaaaaaaaa", "hostbox-template-base:latest") in (
        machine.calls
    )


def test_an_engine_that_does_not_answer_has_removed_no_template(box, machine, tmp_path):
    marker = tmp_path / "base" / "aaaaaaaaaaaa"

    def down(argv):
        raise Failed("Cannot connect to the Docker daemon")

    assert not host.remove_template(replace(box, run=down), marker)
    assert host.remove_template(box, marker)  # no such image, and the engine said so


@pytest.mark.parametrize("silent", [("docker", "tag"), ("docker",)])
def test_an_upgrade_that_cannot_keep_the_old_base_tagged_loads_nothing(
    box, machine, installed, newer, silent
):
    """The load would take `latest` off the old base, its one tag."""

    def refusing(argv):
        if tuple(argv[: len(silent)]) == silent:
            raise Failed("Cannot connect to the Docker daemon")
        return machine(argv)

    machine.calls = []
    with pytest.raises(Failed, match="Cannot connect"):
        host.upgrade(replace(box, run=refusing), newer, FACTS)
    assert not any(call[:2] == ("docker", "load") for call in machine.calls)
    assert version(box) == "0.1.0" and machine.running


def test_install_of_a_newer_release_is_an_upgrade(box, machine, installed, newer):
    host.install(box, newer, FACTS)
    assert version(box) == "0.2.0"
    assert (machine.root / "var/lib/hostbox/backup/0.1.0.sqlite3").is_file()


def test_an_upgrade_records_the_runtime_the_old_hostboxd_ran(
    box, machine, installed, newer
):
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert config["runtime"] and rows(installed, "SELECT runtime FROM meta") == [
        (None,)
    ]
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert rows(installed, "SELECT runtime FROM meta") == [(config["runtime"],)]
    host.rollback(box)
    assert rows(installed, "SELECT runtime FROM meta") == [(None,)]


def test_an_upgrade_keeps_a_runtime_already_recorded(box, machine, installed, newer):
    with closing(sqlite3.connect(installed)) as database, database:
        database.execute("UPDATE meta SET runtime = 'fake'")
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert rows(installed, "SELECT runtime FROM meta") == [("fake",)]


def test_rollback_restores_the_backup(box, machine, installed, newer):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert host.rollback(box) == "0.1.0"
    assert version(box) == "0.1.0" and schema(installed) == SCHEMA_VERSION
    assert machine.running


SERVICE_FILE = "etc/systemd/system/hostboxd.service"
PREVENT = "RestartPreventExitStatus=78\n"
BACKUP = "var/lib/hostbox/backup/0.1.0.sqlite3"
TABLES = "SELECT name, sql FROM sqlite_master ORDER BY name"


@pytest.fixture
def stricter(monkeypatch):
    """The new version ships a stricter unit than the one installed."""
    render = host.render_units

    def rendering(*args, **kwargs):
        files = render(*args, **kwargs)
        unit = "/" + SERVICE_FILE
        return files | {unit: files[unit] + "ProtectHostname=yes\n"}

    monkeypatch.setattr("hostbox.host.install.render_units", rendering)


# The rows of the version a rollback returns to. A path no row matches goes unchecked.
PREVIOUS_ROWS = {
    own.LINK, own.SERVICE, own.SLICE, own.SYSCTL, own.POOL_UNIT, own.POOL_IMAGE,
    own.CONFIG_DIR, own.CONFIG, own.FIREWALL_PATH, own.TOKEN, own.INSTALL_ID,
    own.DATA, own.UPGRADING, own.APPLYING, own.DATABASE, f"{own.DATABASE}-*",
    own.BACKUPS, f"{own.BACKUPS}/[!.]*", own.TEMPLATES, f"{own.TEMPLATES}/*",
    f"{own.TEMPLATES}/*/*",
    *(str(temporary(Path(path))) for path in (
        *SETTINGS, own.TOKEN, own.INSTALL_ID, own.UPGRADING, own.APPLYING,
        f"{own.TEMPLATES}/*/*", own.POOL_UNIT, own.POOL_IMAGE,
    )),
}  # fmt: skip


def previous_rows():
    previous = tuple(row for row in own.PROOFS if row[0] in PREVIOUS_ROWS)
    assert {row for row, _ in previous} == PREVIOUS_ROWS
    return previous


def check_as_the_previous_version(box):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(own, "PROOFS", previous_rows())
        own.check_host(box)


def test_the_previous_version_accepts_what_its_install_leaves(box, installed):
    check_as_the_previous_version(box)


def previous_rollback(box):
    """The previous version's rollback, which a retry runs once the link names it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(own, "PROOFS", previous_rows())
        own.check_places(box)
        moving = host.unfinished(box)
        previous = moving["from"] if moving else host.earlier_version(box)
        backup = box.at(own.BACKUPS) / f"{previous}.sqlite3"
        database = box.at(own.DATABASE)
        host.stop_hostboxd(box)
        host.point_link(box, previous)
        fresh = own.spare(database)
        shutil.copy(backup, fresh)
        fresh.replace(database)
        for suffix in ("-wal", "-shm"):
            own.remove(box, f"{own.DATABASE}{suffix}")
        own.remove(box, own.UPGRADING)
        box.run(("systemctl", "start", "hostboxd"))
        box.ready()
        return previous


def by_the_link(box):
    return previous_rollback if version(box) == "0.1.0" else host.rollback


def rolled_back(box, machine, shipped, rollback=host.rollback):
    assert rollback(box) == "0.1.0" and version(box) == "0.1.0"
    check_as_the_previous_version(box)
    assert (machine.root / SERVICE_FILE).read_text() == shipped
    database = machine.root / "var/lib/hostbox/hostbox.sqlite3"
    assert schema(database) == SCHEMA_VERSION and machine.running
    assert rows(database, TABLES) == rows(machine.root / BACKUP, TABLES)
    for left in ("applying.json", "upgrading.json"):
        assert not (machine.root / "var/lib/hostbox" / left).exists()


def back_on_the_old_unit(box, machine, shipped):
    machine.calls = []
    rolled_back(box, machine, shipped)
    said = [" ".join(call) for call in machine.calls]
    assert said.index("systemctl daemon-reload") < said.index(
        "systemctl enable --now hostboxd"
    )


def test_rollback_writes_the_unit_the_old_version_shipped(
    box, machine, installed, newer, stricter
):
    shipped = (machine.root / SERVICE_FILE).read_text()
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert "ProtectHostname" in (machine.root / SERVICE_FILE).read_text()
    back_on_the_old_unit(box, machine, shipped)


def test_rollback_of_an_interrupted_upgrade_writes_the_old_unit(
    box, machine, installed, newer, stricter
):
    shipped = (machine.root / SERVICE_FILE).read_text()
    with pytest.raises(Failed, match="--rollback"):
        host.upgrade(
            replace(box, ready=hostboxd_never_answers), newer, FACTS, NEW_SCHEMA, GOOD
        )
    back_on_the_old_unit(box, machine, shipped)


def test_rerun_upgrade_and_rollback_each_write_their_own_versions_unit(
    box, machine, release, newer, monkeypatch
):
    render, service = host.render_units, "/" + SERVICE_FILE

    def before(*args, **kwargs):
        files = render(*args, **kwargs)
        return files | {service: files[service].replace(PREVENT, "")}

    unit = machine.root / SERVICE_FILE
    monkeypatch.setattr("hostbox.host.install.render_units", before)
    host.install(box, release, FACTS)
    shipped = unit.read_text()
    assert PREVENT not in shipped
    monkeypatch.setattr("hostbox.host.install.render_units", render)
    host.install(box, release, FACTS)
    assert PREVENT in unit.read_text()
    monkeypatch.setattr("hostbox.host.install.render_units", before)
    host.install(box, release, FACTS)
    monkeypatch.setattr("hostbox.host.install.render_units", render)
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert PREVENT in unit.read_text()
    back_on_the_old_unit(box, machine, shipped)


SAVED = "var/lib/hostbox/backup/.0.1.0.json"


def test_a_backup_without_saved_files_leaves_the_files(
    box, machine, installed, newer, stricter
):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    (machine.root / SAVED).unlink()
    rolled_back(box, machine, (machine.root / SERVICE_FILE).read_text())


@pytest.mark.parametrize(
    "edit",
    [
        lambda saved: saved | {"/etc/passwd": f"{MARK}\n"},
        lambda saved: saved | {"/" + SERVICE_FILE: "[Unit]\n"},
        lambda saved: {k: v for k, v in saved.items() if k != "/" + SERVICE_FILE},
    ],
    ids=["foreign path", "no mark", "a file left out"],
)
def test_a_rollback_refuses_saved_files_hostbox_did_not_write(
    box, machine, installed, newer, edit
):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    saved = json.loads((machine.root / SAVED).read_text())
    (machine.root / SAVED).write_text(json.dumps(edit(saved)))
    machine.calls = []
    with pytest.raises(Refused, match=r"\.0\.1\.0\.json"):
        host.rollback(box)
    assert machine.calls == [] and version(box) == "0.2.0"
    no_copy_left(machine)


@pytest.mark.parametrize("path", SETTINGS)
def test_an_upgrade_refuses_a_missing_generated_file_before_it_changes_anything(
    box, machine, installed, newer, release, request, path
):
    shipped = (machine.root / SERVICE_FILE).read_text()
    (machine.root / path.lstrip("/")).unlink()
    machine.calls = []
    with pytest.raises(Refused, match=f"{path}.*hostbox host install"):
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert machine.calls == [] and version(box) == "0.1.0"
    assert not (machine.root / "var/lib/hostbox/backup").exists()
    host.install(box, release, FACTS)
    request.getfixturevalue("stricter")
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    back_on_the_old_unit(box, machine, shipped)


def test_rollback_writes_back_the_pool_unit_the_old_version_wrote(
    box, machine, release, newer, monkeypatch
):
    host.install(box, release, replace(FACTS, quota_mount=False, data_mounted=False))
    unit = machine.root / own.POOL_UNIT.lstrip("/")
    shipped = unit.read_text()
    monkeypatch.setattr("hostbox.host.disk.UNIT", shipped + "# newer\n")
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert unit.read_text() != shipped
    assert host.rollback(box) == "0.1.0" and unit.read_text() == shipped


def no_copy_left(machine):
    assert not list((machine.root / "var/lib/hostbox").glob(".hostbox.sqlite3.*"))


class Interrupted(BaseException):
    pass


@pytest.fixture(params=["finished", "stopped"])
def upgraded(request, box, machine, installed, newer, stricter):
    shipped = (machine.root / SERVICE_FILE).read_text()
    if request.param == "finished":
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    else:
        with pytest.raises(Failed, match="--rollback"):
            stopping = replace(box, ready=hostboxd_never_answers)
            host.upgrade(stopping, newer, FACTS, NEW_SCHEMA, GOOD)
    for name in SETTINGS:
        with box.at(name).open("a") as file:
            file.write("# changed\n")
    return shipped


# A rollback of a stopped upgrade finds the record, so it writes one file fewer.
ROLLBACK_WRITES = [("finished", n) for n in range(1, 10)] + [
    ("stopped", n) for n in range(1, 9)
]
ROLLBACK_STEPS = ("systemctl stop", "systemctl daemon-reload", "systemctl set-prop",
                  "sysctl -p", "systemctl enable", "ready")  # fmt: skip


@pytest.mark.parametrize(("upgraded", "n"), ROLLBACK_WRITES, indirect=["upgraded"])
@pytest.mark.parametrize("landed", [False, True])
def test_a_rollback_interrupted_in_a_write_resumes(
    box, machine, upgraded, monkeypatch, n, landed
):
    count = iter(range(n - 1, -1, -1))

    def renaming(real):
        def replacing(path, target):
            if next(count) != 0:
                return real(path, target)
            if landed:
                real(path, target)
            raise Interrupted(path)

        return replacing

    with monkeypatch.context() as patch, pytest.raises(Interrupted):
        patch.setattr(os, "replace", renaming(os.replace))
        patch.setattr(os, "rename", renaming(os.rename))
        host.rollback(box)
    no_copy_left(machine)
    rolled_back(box, machine, upgraded, by_the_link(box))


@pytest.mark.parametrize("step", ROLLBACK_STEPS)
def test_a_rollback_interrupted_at_a_step_resumes(box, machine, upgraded, step):
    def run(argv):
        if " ".join(map(str, argv)).startswith(step):
            raise Interrupted(step)
        return box.run(argv)

    with pytest.raises(Interrupted):
        host.rollback(replace(box, run=run, ready=lambda: run(("ready",))))
    no_copy_left(machine)
    rolled_back(box, machine, upgraded, by_the_link(box))


def test_a_rollback_stopped_before_the_files_finishes_through_the_old_version(
    box, machine, upgraded, newer, monkeypatch
):
    with monkeypatch.context() as patch, pytest.raises(Interrupted):
        patch.setattr(host, "lay_down", lambda *_: (_ for _ in ()).throw(Interrupted()))
        host.rollback(box)
    rolled_back(box, machine, upgraded, by_the_link(box))
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert version(box) == "0.2.0"


def test_an_upgrade_never_makes_a_database_that_was_not_there(
    box, machine, installed, newer
):
    installed.unlink()
    with pytest.raises(Refused, match=str(installed.parent)):
        host.upgrade(box, newer, FACTS)
    assert not installed.exists() and machine.running


def test_a_home_unpacked_before_the_mark_is_still_ours(box, machine, installed, newer):
    (machine.root / "opt/hostbox/0.1.0/made-by-hostbox").unlink()
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    assert version(box) == "0.2.0"


def test_an_upgrade_refuses_what_it_did_not_make_in_opt(box, machine, installed, newer):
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


@pytest.mark.parametrize("command", ["upgrade", "rollback", "purge"])
def test_only_this_installs_holders_and_the_versions_go_before_images_change(
    box, machine, installed, newer, command
):
    """Another install on the engine keeps its holders: with none, its stopped
    machines' disks and their template are unused, and a prune deletes them."""
    ours = (machine.root / "etc/hostbox/install_id").read_text().strip()
    if command == "rollback":
        host.upgrade(box, newer, FACTS)
    mine = {"hostbox-keep-disk-m_1", "hostbox-keep-snapshot-sn_1-moving",
            f"hostbox-hold-{ours}-base-aaaaaaaaaaaa"}  # fmt: skip
    theirs = {"hostbox-keep-disk-m_2", "hostbox-hold-another-base-aaaaaaaaaaaa"}
    machine.containers |= mine | theirs | {"hostbox-hold-base-aaaaaaaaaaaa"}
    machine.owners |= dict.fromkeys(mine, ours) | dict.fromkeys(theirs, "another")
    if command == "upgrade":
        host.upgrade(box, newer, FACTS)
    elif command == "rollback":
        host.rollback(box)
    else:
        host.uninstall(box, lambda: None, "host", True, "host")
    # The one no install labels may be the other install's, so it stays.
    assert machine.containers == theirs | {"hostbox-hold-base-aaaaaaaaaaaa"}


def test_an_older_releases_holder_stays_held_through_the_upgrade_and_is_said(
    box, machine, installed, newer, capsys
):
    """It may be another install's, so nothing removes it, and a version stays held
    from `unhold` to the first pass of the new hostboxd, which makes its own."""
    legacy = "hostbox-hold-base-orphan333333"
    marker = machine.root / "var/lib/hostbox/templates/base/orphan333333"
    marker.write_text(f"{'0' * 64}\n")
    machine.containers.add(legacy)
    machine.images.add("orphan333333")
    host.upgrade(box, newer, FACTS)
    assert machine.containers == {legacy}
    assert not [call for call in machine.calls if legacy in call]
    assert ("docker", "rmi", "orphan333333") in machine.calls and marker.exists()
    said = capsys.readouterr().out
    assert "Kept base orphan333333: the engine refused to remove it" in said
    assert f"docker rm {legacy}" in said


def test_a_purge_names_the_version_an_older_releases_holder_keeps_and_the_commands(
    box, machine, installed, capsys
):
    """The holder may be another install's, so the purge leaves it and the version
    it keeps, and says how an owner who knows it is not removes both."""
    legacy = "hostbox-hold-base-orphan333333"
    marker = machine.root / "var/lib/hostbox/templates/base/orphan333333"
    marker.write_text(f"{'0' * 64}\n")
    machine.containers.add(legacy)
    machine.images.add("orphan333333")
    host.uninstall(box, lambda: None, "host", True, "host")
    assert machine.containers == {legacy} and "orphan333333" in machine.images
    said = capsys.readouterr().out
    assert "Kept base orphan333333: the engine refused to remove it" in said
    rmi = "Once nothing needs it: docker rmi orphan333333."
    assert f"docker rm {legacy}. {rmi}" in said
    assert "the next upgrade" not in said


def test_a_purge_ends_naming_each_older_releases_holder_with_one_docker_rm(
    box, machine, installed, capsys
):
    ours = (machine.root / "etc/hostbox/install_id").read_text().strip()
    older = ["hostbox-hold-base-bbbbbbbbbbbb", "hostbox-hold-dev-cccccccccccc"]
    theirs = "hostbox-hold-another-base-aaaaaaaaaaaa"
    mine = f"hostbox-hold-{ours}-base-aaaaaaaaaaaa"
    machine.containers |= {*older, theirs, mine}
    machine.owners |= {theirs: "another", mine: ours}
    host.uninstall(box, lambda: None, "host", True, "host")
    assert machine.containers == {*older, theirs}
    lines = capsys.readouterr().out.splitlines()
    (said,) = [x for x in lines if x.startswith("Holders an older")]
    assert said.endswith(f"no other install needs them: docker rm {' '.join(older)}")
    assert theirs not in said


def test_with_no_install_id_unhold_removes_nothing(box, machine, installed):
    (machine.root / "etc/hostbox/install_id").unlink()
    installed.unlink()
    machine.containers.add("hostbox-hold-base-aaaaaaaaaaaa")
    unhold(box)
    assert not [call for call in machine.calls if call[:2] == ("docker", "rm")]


@pytest.fixture
def published(box, installed, newer, synced):
    from hostbox.dirs import Dirs

    host.upgrade(box, newer, FACTS)
    where = Dirs(box.at(own.CONFIG_DIR), box.at(own.DATA), box.at(own.RUN))
    where.run.mkdir(mode=0o700, parents=True, exist_ok=True)
    (where.run / "hostboxd.pid").write_text(str(os.getpid()))
    where.publish("http://127.0.0.1:8931")
    return where.run / "hostboxd.identity"


def test_rollback_leaves_runtime_acceptable_to_previous_checker(
    box, published, newer, machine, monkeypatch
):
    # The preceding release has exactly these runtime proofs, without identity.
    previous = tuple(row for row in own.RUN_FILES if row[0] != "hostboxd.identity")
    with monkeypatch.context() as old:
        old.setattr(own, "RUN_FILES", previous)
        with pytest.raises(Refused, match="hostboxd.identity"):
            own.check_host(box)
    assert host.rollback(box) == "0.1.0"
    monkeypatch.setattr(own, "RUN_FILES", previous)
    own.check_host(box)
    assert not published.exists()
    assert published.with_suffix(".pid").exists()
    assert published.with_suffix(".url").exists()
    host.upgrade(box, newer, FACTS)
    assert version(box) == "0.2.0" and machine.running


@pytest.mark.parametrize(
    "case", ["foreign", "symlink", "live", "other port", "hardlink", "stale"]
)
def test_rollback_preserves_uncertain_identity(box, published, case, tmp_path):
    held = None
    if case == "foreign":
        published.write_text("unrelated")
    elif case == "symlink":
        published.symlink_to(published.rename(tmp_path / "other"))
    elif case == "live":
        held = hold(published.with_suffix(".pid"))
    elif case == "stale":
        os.utime(published, (1, 1))
    elif case == "other port":
        published.with_suffix(".url").write_text("http://127.0.0.1:9999")
    else:
        os.link(published, tmp_path / "keep")
    before = published.read_bytes()
    try:
        with pytest.raises((Failed, Refused)):
            host.rollback(box)
        assert version(box) == "0.2.0"
        assert published.read_bytes() == before
        assert published.is_symlink() == (case == "symlink")
    finally:
        if held is not None:
            os.close(held)


def test_rollback_cannot_retire_a_restarted_daemon(box, published, monkeypatch):
    stop = host.stop_hostboxd
    locked = []

    def restarted(box):
        stop(box)
        locked.append(hold(published.with_suffix(".pid")))

    monkeypatch.setattr(host, "stop_hostboxd", restarted)
    try:
        with pytest.raises(Refused, match="cannot verify"):
            host.rollback(box)
        assert published.exists() and version(box) == "0.2.0"
    finally:
        for fd in locked:
            os.close(fd)


@pytest.fixture
def failed_restart(box, published):
    from hostbox.client.client import daemon_identity
    from hostbox.dirs import Dirs

    where = Dirs(box.at(own.CONFIG_DIR), box.at(own.DATA), published.parent)
    pid, url = published.with_suffix(".pid"), published.with_suffix(".url")
    # systemd preserves both records. The next start claims the PID, then fails to bind.
    published.write_text(where.binding(os.getpid() + 1, url.read_text()))
    for path in (published, url):
        os.utime(path, (1, 1))
    fd = hold(pid)
    assert fd is not None
    try:
        assert daemon_identity(where) is None
    finally:
        os.close(fd)

    return published


def test_rollback_after_failed_restart(box, failed_restart, machine, monkeypatch):
    published = failed_restart
    pid, url = published.with_suffix(".pid"), published.with_suffix(".url")
    link = host.point_link

    def guarded(box, version):
        assert not machine.running and not published.exists()
        assert hold(pid) is None
        link(box, version)

    start = host.start

    def restarting(box, changed):
        fd = hold(pid)
        assert fd is not None
        os.close(fd)
        start(box, changed)

    monkeypatch.setattr(host, "start", restarting)
    monkeypatch.setattr(host, "point_link", guarded)
    assert host.rollback(box) == "0.1.0"
    assert not published.exists() and machine.running
    assert pid.read_text() == str(os.getpid())
    assert url.read_text() == "http://127.0.0.1:8931"


@pytest.mark.parametrize("case", [
    "owner", "writable", "wrong config", "bad pid", "other port",
    "partial", "missing url", "link", "hardlink", "restart",
])
def test_failed_restart_still_requires_proof(
    box, failed_restart, case, tmp_path, monkeypatch
):
    path = failed_restart
    url = path.with_suffix(".url")
    pid = path.with_suffix(".pid")
    if case == "owner":
        lstat = Path.lstat

        def foreign_owner(entry):
            info = lstat(entry)
            if entry != path:
                return info
            values = list(info)
            values[4] = info.st_uid + 1
            return os.stat_result(values)

        monkeypatch.setattr(Path, "lstat", foreign_owner)
    elif case == "writable":
        url.chmod(0o666)
    elif case in ("wrong config", "bad pid", "other port"):
        fields = path.read_text().split()
        fields[{"wrong config": 1, "bad pid": 2, "other port": 3}[case]] = (
            "http://127.0.0.1:9999" if case == "other port" else "0"
        )
        path.write_text(" ".join(fields))
        os.utime(path, (1, 1))
    elif case == "partial":
        # New identity written but URL publication never ran.
        old = f" {os.getpid() + 1} "
        path.write_text(path.read_text().replace(old, f" {os.getpid()} "))
    elif case == "missing url":
        url.unlink()
    elif case == "link":
        url.symlink_to(url.rename(tmp_path / "old"))
    elif case == "hardlink":
        os.link(pid, tmp_path / "alias")
    elif case == "restart":
        stop = host.stop_hostboxd

        def restarted(box):
            stop(box)
            held.append(hold(pid))

        monkeypatch.setattr(host, "stop_hostboxd", restarted)
    held = []
    before = path.read_bytes()
    try:
        with pytest.raises(Refused):
            host.rollback(box)
        assert version(box) == "0.2.0" and path.read_bytes() == before
    finally:
        for fd in held:
            os.close(fd)


def test_new_identity_with_url_tied_to_pid_is_incomplete(box, published):
    for suffix in (".pid", ".url"):
        os.utime(published.with_suffix(suffix), (10, 10))
    os.utime(published, (11, 11))
    with pytest.raises(Refused):
        host.rollback(box)
    assert published.exists() and version(box) == "0.2.0"


def test_retry_after_retirement_refuses_competing_start(box, published, monkeypatch):
    pid = published.with_suffix(".pid")

    def fail(*args):
        raise Failed("interrupted")

    with monkeypatch.context() as first:
        first.setattr(host, "point_link", fail)
        with pytest.raises(Failed, match="interrupted"):
            host.rollback(box)
    assert not published.exists()
    probe = hold(pid)
    assert probe is not None
    os.close(probe)

    stop = host.stop_hostboxd
    held = []

    def competing(box):
        stop(box)
        held.append(hold(pid))
        assert held[-1] is not None

    with monkeypatch.context() as second:
        second.setattr(host, "stop_hostboxd", competing)
        second.setattr(host, "restore", lambda *args: pytest.fail("raced restore"))
        try:
            with pytest.raises(Refused):
                host.rollback(box)
        finally:
            for fd in held:
                os.close(fd)
    assert version(box) == "0.2.0"
    guarded_rollback(box, pid, monkeypatch)


@pytest.mark.parametrize("missing", ["identity", "pid", "run"])
def test_legacy_rollback_excludes_first_start(box, published, monkeypatch, missing):
    pid = published.with_suffix(".pid")
    published.unlink()
    if missing != "identity":
        pid.unlink()
    if missing == "run":
        published.with_suffix(".url").unlink()
        published.parent.rmdir()
    guarded_rollback(box, pid, monkeypatch)


def guarded_rollback(box, pid, monkeypatch):
    calls = []

    def guard(module, name):
        original = getattr(module, name)

        def checked(*args):
            if name != "read" or calls:
                assert pid.exists() and hold(pid) is None
            calls.append(name)
            return original(*args)

        monkeypatch.setattr(module, name, checked)

    guard(host.undo, "read")
    guard(host, "restore")
    guard(host, "point_link")
    start = host.start

    def released(*args):
        fd = hold(pid)
        assert fd is not None
        os.close(fd)
        calls.append("start")
        start(*args)

    monkeypatch.setattr(host, "start", released)
    assert host.rollback(box) == "0.1.0"
    assert calls == ["read", "read", "restore", "point_link", "start"]


@pytest.mark.parametrize("case", ["missing pid", "equal wrong pid", "url replaced"])
def test_rollback_refuses_incomplete_proof(box, published, case, monkeypatch):
    pid = published.with_suffix(".pid")
    url = published.with_suffix(".url")
    if case == "missing pid":
        pid.unlink()
    elif case == "equal wrong pid":
        pid.write_text(str(os.getpid() + 1))
        for path in (published, pid, url):
            os.utime(path, (10, 10))
    else:
        read = Path.read_text

        def swapped(path, *args, **kwargs):
            text = read(path, *args, **kwargs)
            if path == url:
                replacement = url.with_suffix(".new")
                replacement.write_text(text)
                replacement.replace(url)
            return text

        monkeypatch.setattr(Path, "read_text", swapped)
    with pytest.raises(Refused):
        host.rollback(box)
    assert published.exists() and version(box) == "0.2.0"
    if case == "missing pid":
        assert not pid.exists()


@pytest.mark.parametrize("case", ["writable pid", "writable run", "alias"])
def test_legacy_guard_refuses_unsafe_lock(box, published, case, tmp_path):
    pid = published.with_suffix(".pid")
    published.unlink()
    if case == "writable pid":
        pid.chmod(0o666)
    elif case == "writable run":
        pid.parent.chmod(0o777)
    else:
        os.link(pid, tmp_path / "alias")
    with pytest.raises(Refused):
        host.rollback(box)
    assert version(box) == "0.2.0"
