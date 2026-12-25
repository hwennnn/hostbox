import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at, tree
from test_store import MACHINE, NOW
from test_upgrade import GOOD, NEW_SCHEMA, hostboxd_never_answers

from hostbox.cli import host as cli
from hostbox.domain import types as t
from hostbox.host import install as host
from hostbox.host.plan import Refused
from hostbox.store.store import SCHEMA_VERSION, Store

MADE = """INSERT INTO tokens (id, name, scope, max_machines, sha256, created)
          VALUES ('tk_later', 'later', 'own', 5, 'x', '2026-11-21')"""
SAID = """\
The rollback to 0.1.0 restores the database as it was before the upgrade, and \
undoes these changes made since:
  Tokens revoked since the upgrade stay revoked (1): laptop (tk_laptop)
  Tokens made since, which stop working (1): later (tk_later)
  Machines made since, which leave the list and leave their disks as orphans (1): \
m-later (m_later)
  Machines deleted since, which come back with no disk (1): m-gone (m_gone)
  Machines changed since, which go back to how they were (1): m-moved (m_moved: \
running now, stopped after; env as it was)
  Snapshots made since, which leave the list as orphans (1): later (sn_later)
  Snapshots deleted since, which come back with nothing saved (1): old (sn_old)
  Secrets made since, which are gone (1): NEW
  Secrets removed since, which come back (1): OLD
  Secrets changed since, which get their old value back (1): ROTATED"""
LATE = """\
The rollback to 0.1.0 restores the database as it was before the upgrade, and \
undoes these changes made since:
  Secrets made since, which are gone (1): LATE
"""
MORE = """
While hostboxd stopped, it wrote more, and the rollback undoes this too:
  Secrets made since, which are gone (2): NEW, LATE
"""


def a_machine(id, **changes):
    return t.Machine(**MACHINE | dict(id=id, name=id.replace("_", "-")) | changes)


def a_token(id):
    return t.Token(
        id=id, name=id[3:], scope=t.TokenScope.OWN, machine_id=None, max_machines=5,
        sha256=id, created=NOW, expires=None, last_used=None, revoked=None,
    )  # fmt: skip


def a_secret(name, value="one", version=1):
    return t.Secret(
        name=name, value=value, delivery="header", hosts=("pypi.org",),
        header="Authorization", format="{value}", version=version, updated=NOW,
    )  # fmt: skip


def a_snapshot(id, machine_id="m_kept"):
    return t.Snapshot(
        id=id, name=id[3:], machine_id=machine_id, template_id="base",
        template_version="1", disk_gib=1, size_bytes=1, state=t.SnapshotState.READY,
        created_at=NOW,
    )  # fmt: skip


def sql(path, statement):
    with closing(sqlite3.connect(path)) as data, data:
        return data.execute(statement).fetchall()


@pytest.fixture
def database(box, machine, release):
    host.install(box, release, FACTS)
    return machine.root / "var/lib/hostbox/hostbox.sqlite3"


@pytest.fixture
def newer(tmp_path):
    return release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")


@pytest.fixture
def changed_since(box, database, newer):
    """A host where every kind of row changed between the upgrade and the rollback."""
    with closing(Store(database)) as store, store.transaction() as tx:
        for id in ("m_kept", "m_gone", "m_moved"):
            tx.insert_machine(a_machine(id))
        tx.insert_token(a_token("tk_laptop"))
        tx.insert_token(a_token("tk_kept"))
        tx.insert_token(a_token("tk_ended"))
        tx.revoke_token("tk_ended", NOW)
        tx.put_secret(a_secret("OLD"))
        tx.put_secret(a_secret("ROTATED"))
        tx.insert_snapshot(a_snapshot("sn_old"))
    host.upgrade(box, newer, FACTS)
    with closing(Store(database)) as store, store.transaction() as tx:
        tx.insert_machine(a_machine("m_later", state="running"))
        tx.insert_token(a_token("tk_later"))
        tx.revoke_token("tk_laptop", NOW)
        tx.put_secret(a_secret("NEW"))
        tx.put_secret(a_secret("ROTATED", "two", 2))
        tx.delete_secret("OLD")
        tx.insert_snapshot(a_snapshot("sn_later", "m_later"))
        tx.drop_snapshot("sn_old")
    sql(database, "UPDATE machines SET state = 'deleted' WHERE id = 'm_gone'")
    sql(database, """UPDATE machines SET state = 'running', env = '{"A":"1"}'
                     WHERE id = 'm_moved'""")  # fmt: skip
    return database


def noticed(box):
    seen = []
    host.rollback(box, lambda lines: seen.extend(lines) or True)
    return "\n".join(seen)


def test_a_rollback_says_what_it_undoes_and_then_what_it_left(
    box, machine, changed_since, capsys
):
    assert noticed(box) == SAID
    assert capsys.readouterr().out == (
        "Left as orphans: m-later (m_later), later (sn_later). sudo hostbox admin gc "
        "--disks --snapshots lists what is left, and with --yes removes it.\n"
    )
    assert sql(changed_since, "SELECT id FROM machines WHERE id = 'm_later'") == []
    # A token revoked since the upgrade stays revoked.
    revoked = "SELECT id, revoked IS NOT NULL FROM tokens ORDER BY id"
    stayed = [("tk_ended", 1), ("tk_kept", 0), ("tk_laptop", 1)]
    assert sql(changed_since, revoked) == stayed
    # In the backup too, which the old version's rollback restores when run again.
    backup = machine.root / "var/lib/hostbox/backup/0.1.0.sqlite3"
    assert sql(backup, revoked) == stayed
    assert {p.name for p in backup.parent.iterdir()} == {".0.1.0.json", backup.name}
    assert sql(changed_since, "PRAGMA integrity_check") == [("ok",)]


def test_refused_or_off_a_terminal_a_rollback_changes_nothing(
    box, machine, changed_since, capsys
):
    before, machine.calls = tree(machine.root), []
    for confirm in (lambda lines: False, cli.agreed(False, lambda: None)):
        with pytest.raises(Refused, match="nothing is changed"):
            host.rollback(box, confirm)
    assert tree(machine.root) == before and machine.calls == []
    assert "run it again with --yes" in capsys.readouterr().err
    host.rollback(box, cli.agreed(True, lambda: None))
    assert host.installed_version(box) == "0.1.0"


@pytest.fixture
def half_done(box, database, newer):
    """The migration to a newer schema committed, and hostboxd never answered."""
    with pytest.raises(host.Failed, match="--rollback"):
        upgrading = replace(box, ready=hostboxd_never_answers)
        host.upgrade(upgrading, newer, FACTS, NEW_SCHEMA, GOOD)
    sql(database, MADE)
    return database


def test_a_half_done_upgrade_says_what_it_undoes_in_the_newer_schema(box, half_done):
    assert "stop working (1): later (tk_later)" in noticed(box)
    assert sql(half_done, "SELECT schema_version FROM meta") == [(SCHEMA_VERSION,)]


@pytest.mark.parametrize("newer_schema", [
    "ALTER TABLE tokens RENAME COLUMN revoked TO ended",
    "ALTER TABLE tokens RENAME TO credentials",
    "DROP TABLE snapshots",
])  # fmt: skip
def test_a_newer_schema_the_notice_cannot_read_never_stops_the_rollback(
    box, half_done, newer_schema, capsys
):
    sql(half_done, newer_schema)
    with pytest.raises(Refused, match="nothing is changed"):
        host.rollback(box, cli.agreed(False, lambda: None))
    said = noticed(box)
    assert "cannot be read" in said and "everything since the upgrade is undone" in said
    assert "Tokens revoked since the upgrade work again" in said
    assert "Disks and snapshots made since the upgrade stay" in capsys.readouterr().out
    assert sql(half_done, "SELECT schema_version FROM meta") == [(SCHEMA_VERSION,)]


@pytest.mark.parametrize("running, changed", [(True, False), (False, True)])
def test_what_hostboxd_wrote_until_it_stopped_is_asked_for_again(
    box, machine, database, newer, running, changed, request, capsys
):
    def run(argv):
        if tuple(argv) == ("systemctl", "stop", "hostboxd"):
            with closing(Store(database)) as store, store.transaction() as tx:
                tx.put_secret(a_secret("LATE"))
        return machine(argv)

    if changed:
        request.getfixturevalue("changed_since")
    else:
        host.upgrade(box, newer, FACTS)
    machine.running, late = running, replace(box, run=run)
    capsys.readouterr()
    answers = iter([True, False] if changed else [False])
    with pytest.raises(Refused, match="nothing is changed") as refused:
        host.rollback(late, lambda lines: print(*lines, sep="\n") or next(answers))
    assert capsys.readouterr().out == (f"{SAID}{MORE}" if changed else LATE)
    assert ("runs again" if running else "stays stopped") in str(refused.value)
    assert machine.running is running and host.installed_version(box) == "0.2.0"
    assert not (machine.root / "var/lib/hostbox/upgrading.json").exists()
    host.rollback(late, cli.agreed(True, lambda: None))
    assert "LATE" in capsys.readouterr().out and host.installed_version(box) == "0.1.0"
    assert sql(database, "SELECT name FROM secrets WHERE name = 'LATE'") == []


def test_a_refusal_starts_a_hostboxd_that_systemd_was_about_to_start_again(
    box, machine, database, newer
):
    """A crash-looping hostboxd is between starts, so it is not active, and stopping
    it cancels the start systemd had pending: a refusal puts that back."""

    def run(argv):
        if tuple(argv) == ("systemctl", "stop", "hostboxd"):
            machine.state = ""
            with closing(Store(database)) as store, store.transaction() as tx:
                tx.put_secret(a_secret("LATE"))
        return machine(argv)

    host.upgrade(box, newer, FACTS)
    machine.running, machine.state = False, "activating"
    with pytest.raises(Refused, match="hostboxd runs again as it was"):
        host.rollback(replace(box, run=run), lambda lines: False)
    assert machine.running
