import sqlite3
from contextlib import closing

import pytest
from install_fakes import FACTS, release_at
from test_after_a_cut import UNFINISHED, said
from test_rollback_notice import a_machine, a_token
from test_upgrade import GOOD, NEW_SCHEMA

from hostbox.host import install as host
from hostbox.host.own import SETTINGS
from hostbox.store.store import SCHEMA_VERSION, Store

DATA = "var/lib/hostbox"
LATEST = "hostbox-template-base:latest"
# Each boundary the upgrade passes, as the function it dies at and on which side.
BOUNDARIES = {
    "unpacked": ("add_base", "before"),
    "templates loaded": ("stop_hostboxd", "before"),
    "hostboxd stopped": ("stop_hostboxd", "after"),
    "backed up": ("back_up", "after"),
    "migrated": ("migrate", "after"),
    "link moved": ("point_link", "after"),
    "files laid down": ("apply", "before"),
    "hostboxd restarted": ("remove_homes", "before"),
}


class Killed(BaseException):
    """What SIGKILL leaves: no `except` of the upgrade runs."""


def dump(database):
    with closing(sqlite3.connect(database)) as data:
        return list(data.iterdump())


def settings(box):
    return {name: box.at(name).read_text() for name in SETTINGS}


def tagged_latest(machine):
    calls = [c for c in machine.calls if c[:2] == ("docker", "tag") and c[3] == LATEST]
    return calls[-1][2]


@pytest.fixture
def newer(tmp_path):
    return release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")


@pytest.fixture
def killed(request, box, machine, release, newer, monkeypatch):
    """An upgrade from 0.1.0 to 0.2.0 killed at one boundary, on a host with a
    running machine, a stopped one, and an agent token."""
    host.install(box, release, FACTS)
    database = machine.root / DATA / "hostbox.sqlite3"
    with closing(Store(database)) as store, store.transaction() as tx:
        tx.insert_machine(a_machine("m_data", state="running"))
        tx.insert_machine(a_machine("m_stopped", state="stopped"))
        tx.insert_token(a_token("tk_agent"))
    before = dump(database), settings(box)
    name, side = BOUNDARIES[request.param]
    real = getattr(host, name)

    def dying(*args, **kwargs):
        if side == "after":
            real(*args, **kwargs)
        raise Killed(request.param)

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(host, name, dying)
        host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    machine.calls = []
    return before


@pytest.mark.parametrize("killed", BOUNDARIES, indirect=True)
def test_status_and_doctor_say_the_upgrade_did_not_finish(
    box, monkeypatch, capsys, killed
):
    for argv in (["host", "status"], ["doctor"]):
        out = " ".join(said(box, monkeypatch, capsys, *argv).split())
        assert UNFINISHED[1:] in out


@pytest.mark.parametrize("killed", BOUNDARIES, indirect=True)
def test_the_same_upgrade_again_finishes_it(
    box, machine, newer, monkeypatch, capsys, killed
):
    host.upgrade(box, newer, FACTS, NEW_SCHEMA, GOOD)
    database = machine.root / DATA / "hostbox.sqlite3"
    with closing(sqlite3.connect(database)) as data:
        assert data.execute("SELECT schema_version FROM meta").fetchone()[0] == (
            NEW_SCHEMA
        )
        ids = {row[0] for row in data.execute("SELECT id FROM machines")}
        tokens = {row[0] for row in data.execute("SELECT id FROM tokens")}
    assert {"m_data", "m_stopped"} <= ids and "tk_agent" in tokens
    assert host.installed_version(box) == "0.2.0" and machine.running
    assert tagged_latest(machine) == "bbbbbbbbbbbb"
    assert not (machine.root / DATA / "upgrading.json").exists()
    assert "did not finish" not in said(box, monkeypatch, capsys, "host", "status")


@pytest.mark.parametrize("killed", BOUNDARIES, indirect=True)
def test_a_rollback_puts_back_the_old_version_as_it_was(
    box, machine, monkeypatch, capsys, killed
):
    assert host.rollback(box) == "0.1.0"
    rows, files = killed
    database = machine.root / DATA / "hostbox.sqlite3"
    assert dump(database) == rows and settings(box) == files
    with closing(sqlite3.connect(database)) as data:
        assert data.execute("SELECT schema_version FROM meta").fetchone()[0] == (
            SCHEMA_VERSION
        )
    assert host.installed_version(box) == "0.1.0" and machine.running
    assert tagged_latest(machine) == "aaaaaaaaaaaa"
    assert not (machine.root / DATA / "upgrading.json").exists()
    assert "did not finish" not in said(box, monkeypatch, capsys, "host", "status")


def test_a_rollback_never_restores_the_backup_an_upgrade_before_left(
    box, machine, release, newer, monkeypatch
):
    host.install(box, release, FACTS)
    host.upgrade(box, newer, FACTS)
    host.rollback(box)
    database = machine.root / DATA / "hostbox.sqlite3"
    with closing(Store(database)) as store, store.transaction() as tx:
        tx.insert_token(a_token("tk_since"))
    real = host.stop_hostboxd

    def dying(box):
        real(box)
        raise Killed

    with monkeypatch.context() as patch, pytest.raises(Killed):
        patch.setattr(host, "stop_hostboxd", dying)
        host.upgrade(box, newer, FACTS)
    host.rollback(box)
    with closing(sqlite3.connect(database)) as data:
        assert data.execute("SELECT 1 FROM tokens WHERE id = 'tk_since'").fetchone()
