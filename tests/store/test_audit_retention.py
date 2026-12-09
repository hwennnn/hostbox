import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import hostbox.store.store as store_module
from hostbox.domain import types as t
from hostbox.store.store import Store

NOW = datetime(2026, 12, 8, tzinfo=UTC)


def entry(n: int, age: timedelta) -> t.Audit:
    return t.Audit(
        seq=None, at=NOW - age, token_id="tok_a", token_name="a",
        scope=t.TokenScope.OWN, call="POST /v1/machines", machine_id=None,
        status=202, code=None, command=None,
    )  # fmt: skip


def kept(store) -> list[int]:
    with store.read() as tx:
        return [s for (s,) in tx._conn.execute("SELECT seq FROM audit ORDER BY seq")]


def test_the_trail_keeps_30_days_and_its_newest_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "AUDIT_KEPT", 5)
    monkeypatch.setattr(store_module, "AUDIT_BATCH", 2)
    with closing(Store(tmp_path / "db")) as store:
        old = [entry(n, timedelta(days=31)) for n in range(2)]
        new = [entry(n, timedelta(days=29)) for n in range(6)]
        with store.records() as tx:
            tx.keep_audit(old + new, NOW)
        assert kept(store) == [3, 4, 5, 6, 7, 8]  # two of the three past a bound
        with store.records() as tx:
            tx.keep_audit([], NOW)
        assert kept(store) == [4, 5, 6, 7, 8]
        with store.records() as tx:
            tx.keep_audit([], NOW + timedelta(days=2))
        assert kept(store) == [6, 7, 8]


def test_entries_held_in_memory_are_written_at_close(tmp_path):
    with closing(Store(tmp_path / "db")) as store:
        store.note(entry(0, timedelta()))
    with closing(Store(tmp_path / "db")) as store:
        assert kept(store) == [1]


def test_a_schema_8_database_gains_an_empty_trail_and_keeps_its_rows(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    with closing(Store(path)) as store, store.transaction() as tx:
        tx._conn.execute("INSERT INTO events (at, kind, data) VALUES ('x', 'k', '{}')")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE audit")
        db.execute("UPDATE meta SET schema_version = 8")
    with closing(Store(path)) as store, store.read() as tx:
        assert tx._conn.execute("SELECT count(*) FROM audit").fetchone()[0] == 0
        assert tx._conn.execute("SELECT count(*) FROM events").fetchone()[0] == 1
        assert store.meta.schema_version == 10
