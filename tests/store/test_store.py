import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID

import pytest

from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode
from hostbox.store.store import (
    META,
    MIGRATIONS,
    SCHEMA,
    SCHEMA_VERSION,
    STEPS_KEPT,
    NewerSchema,
    Refused,
    Store,
    Transaction,
    fingerprint,
)

NOW = datetime(2026, 11, 5, 12, 0, 0, 5, tzinfo=UTC)
ROOMY = t.Budget(max_instances=99, mem_budget_mib=99_999, vcpu_budget=99)
ROW = dict(created_at=NOW, updated_at=NOW, priority="batch")
MACHINE = dict.fromkeys(f.name for f in fields(t.Machine)) | ROW | dict(
    template_id="base", template_version="1", template_digest="d", vcpus=1, mem_mib=512,
    disk_gib=1, idle_action="stop", idle_after_seconds=60, max_run_minutes=-1,
    egress_mode="none", egress_hosts=(), secrets=(), metadata={}, env={}, revision=1,
    state="stopped", desired_state="stopped", last_activity_at=NOW, start_on_boot=False,
)  # fmt: skip
OPERATION = dict.fromkeys(f.name for f in fields(t.Operation)) | ROW | dict(
    machine_id="m_1", type="start", state="queued", trigger="api", enqueued_at=NOW,
    steps=(),
)  # fmt: skip


def machine(id="m_1"):
    return t.Machine(**MACHINE | dict(id=id, name=id.replace("_", "-")))


def operation(id="op_1", **changes):
    return t.Operation(**OPERATION | dict(id=id) | changes)


def idempotency(key, created_at=NOW):
    return t.Idempotency(
        key=key, fingerprint="f", status=202, response="", created_at=created_at
    )


def slot(m="m_1", i="i_1"):
    return t.Slot(machine_id=m, instance_id=i, vcpus=1, mem_mib=512, acquired_at=NOW)


@pytest.fixture
def store(tmp_path):
    with closing(Store(tmp_path / "hostbox.sqlite3")) as store:
        with store.transaction() as tx:
            tx.insert_machine(machine())
        yield store


@pytest.mark.parametrize("shared", [True, False], ids=["one-store", "store-per-thread"])
@pytest.mark.parametrize(
    "limit",
    [{"max_instances": 4}, {"mem_budget_mib": 2048}, {"vcpu_budget": 4}],
    ids=["instances", "memory", "vcpus"],
)
def test_concurrent_acquire_never_exceeds_budget(tmp_path, limit, shared):
    workers, path, budget = 12, tmp_path / "hostbox.sqlite3", replace(ROOMY, **limit)
    first = Store(path)
    stores = [first if shared else Store(path) for _ in range(workers)]
    with first.transaction() as tx:
        for n in range(workers):
            tx.insert_machine(machine(f"m_{n}"))
    start = Barrier(workers)

    def race(n, round_):
        start.wait()
        with stores[n].transaction() as tx:
            return tx.acquire_slot(slot(f"m_{n}", f"i_{n}_{round_}"), budget)

    with ThreadPoolExecutor(workers) as pool:
        for round_ in range(10):
            granted = pool.map(race, range(workers), [round_] * workers)
            assert sum(s is not None for s in granted) == 4
            with first.transaction() as tx:
                assert len(tx.slots()) == 4
                for n in range(workers):
                    tx.release_slot(f"m_{n}", NOW)
    for each in {*stores}:
        each.close()


def test_second_active_operation_is_refused(store):
    running = operation(state="running")
    with store.transaction() as tx:
        tx.insert_operation(running)
    with pytest.raises(Refused) as refused, store.transaction() as tx:
        tx.insert_operation(operation("op_2"))
    assert refused.value.code is HttpErrorCode.OPERATION_CONFLICT
    assert refused.value.operation_id == "op_1"
    with store.transaction() as tx:
        tx.write_operation(replace(running, state="failed", error_code="superseded"))
        tx.insert_operation(operation("op_delete", type="delete"))
        assert tx.write_operation(running) is None
        assert tx.active_operation("m_1").id == "op_delete"


def test_stale_revision_write_is_a_noop(store):
    with store.transaction() as tx:
        read_by_reaper = tx.machine("m_1")
        changed = replace(read_by_reaper, delete_at=NOW, env={"A": "1"})
        written = tx.write_machine(changed)
        assert written.revision == read_by_reaper.revision + 1
        assert tx.write_machine(replace(read_by_reaper, state="stopping")) is None
        assert tx.machine("m_1") == written


def test_idempotency_replay_and_conflict(store):
    first = idempotency("k")
    with pytest.raises(KeyboardInterrupt), store.transaction() as tx:
        tx.remember(first)
        tx.insert_operation(operation())
        raise KeyboardInterrupt
    with store.transaction() as tx:
        assert tx.replay("k", "f") is None
        assert tx.active_operation("m_1") is None
        tx.remember(first)
    with store.transaction() as tx:
        assert tx.replay("k", "f") == first
    with pytest.raises(Refused) as refused, store.transaction() as tx:
        tx.replay("k", "other body")
    assert refused.value.code is HttpErrorCode.IDEMPOTENCY_CONFLICT


def test_slot_and_instance_id_move_together_and_repeat_safely(store):
    with store.transaction() as tx:
        assert tx.acquire_slot(slot(i="i_1"), ROOMY).instance_id == "i_1"
        assert tx.acquire_slot(slot(i="i_2"), ROOMY).instance_id == "i_1"
        held = tx.machine("m_1")
        assert (held.instance_id, held.revision) == ("i_1", 2)
        assert tx.write_machine(replace(held, instance_id=None)).instance_id == "i_1"
        tx.release_slot("m_1", NOW)
        tx.release_slot("m_1", NOW)
        assert tx.slots() == []
        assert (tx.machine("m_1").instance_id, tx.machine("m_1").revision) == (None, 4)


def test_events_read_after_seq_in_commit_order(store):
    with store.transaction() as tx:
        start = tx.last_event()
        first = tx.append_event(NOW, "machine", {"a": 1}, "m_1")
        second = tx.append_event(NOW, "operation", {}, operation_id="op_1")
        assert (first.at, first.machine_id, first.data) == (NOW, "m_1", {"a": 1})
        assert tx.events_after(start, 10) == [first, second]
        assert tx.events_after(start, 1) == [first]
        assert tx.events_after(first.seq, 10) == [second]


def test_a_state_change_writes_its_event_in_the_same_commit(store):
    with store.transaction() as tx:
        (made,) = tx.events_after(0, 10)
        row = tx.machine("m_1")
        assert (made.kind, made.machine_id) == ("machine_state", "m_1")
        assert (made.at, made.data) == (row.updated_at, {"state": row.state})
        row = tx.write_machine(replace(row, name="same-state"))
        assert tx.events_after(made.seq, 10) == []
        tx.write_machine(replace(row, state=t.MachineState.DELETED))
        (moved,) = tx.events_after(made.seq, 10)
        assert moved.data == {"state": "deleted"}


def test_install_id_is_made_once_per_file(tmp_path):
    with closing(Store(tmp_path / "hostbox.sqlite3")) as store:
        first = store.meta
    with closing(Store(tmp_path / "hostbox.sqlite3")) as store:
        assert store.meta == first
    assert str(UUID(first.install_id)) == first.install_id
    assert first.schema_version == SCHEMA_VERSION


SECOND_MACHINES = (
    MIGRATIONS[2][0]
    .replace("machines_new", "machines")
    .replace(
        "seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE",
        "id TEXT PRIMARY KEY",
    )
)


def second_schema(path, machines=(), keys=()):
    """A database as schema 2 made it, whose machine rowids a purge can free."""
    rest = SCHEMA.read_text().split(";", 1)[1]
    meta = f"{META}; INSERT INTO meta (install_id, schema_version) VALUES "
    meta += f"('{UUID(int=1)}', 2)"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(f"{meta}; {SECOND_MACHINES}; {rest}")
        db.execute(MIGRATIONS[3][0])
        with db:
            for row in machines:
                Transaction(db).insert_machine(row)
            for key in keys:
                Transaction(db).remember(replace(idempotency(key), response=key))
        db.execute("ALTER TABLE machines DROP COLUMN start_on_boot")
        db.execute("DROP INDEX tokens_made_by")
        db.execute("ALTER TABLE tokens DROP COLUMN made_by")
        db.execute("ALTER TABLE meta DROP COLUMN runtime")
        db.execute("ALTER TABLE operations DROP COLUMN steps")
        db.execute("DROP INDEX operations_of_maker")
        db.execute("ALTER TABLE operations DROP COLUMN maker")


def test_a_second_schema_keeps_its_machines_and_never_reuses_a_seq(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    rows = [machine("m_1"), replace(machine("m_2"), state="deleted")]
    second_schema(path, rows)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE machines SET rowid = 7 WHERE id = 'm_2'")
    with closing(Store(path)) as store, store.transaction() as tx:
        assert store.meta.schema_version == SCHEMA_VERSION
        assert tx.machines() == rows and tx.last_machine() == 7
        tx.purge_tombstones(NOW + timedelta(days=8))
        tx.insert_machine(machine("m_3"))
        assert tx.last_machine() == 8


def first_schema(path, keys):
    second_schema(path, keys=keys)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("ALTER TABLE machines DROP COLUMN token_id")
        db.execute("ALTER TABLE snapshots DROP COLUMN token_id")
        db.execute("ALTER TABLE operations DROP COLUMN token_id")
        db.execute("DROP TABLE tokens")
        db.execute("UPDATE meta SET schema_version = 1")


def test_a_first_schema_gains_the_token_columns_on_open(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    first_schema(path, ["k"])
    with closing(Store(path)) as store, store.transaction() as tx:
        assert tx.machines() == [] and tx.snapshots() == []
        assert tx.operation_page(None, None, None, 1) == []
        assert tx.replay("k", "f") is None and tx.replay("owner/k", "f")
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT token_id FROM operations").fetchall() == []


@pytest.mark.parametrize(
    "keys",
    [
        ("k", "owner/k"), ("owner/k", "k"),
        ("owner/owner/k", "k", "owner/k"), ("k", "owner/k", "owner/owner/k"),
    ],
)  # fmt: skip
def test_a_key_that_looks_moved_already_moves_like_any_other(tmp_path, keys):
    path = tmp_path / "hostbox.sqlite3"
    first_schema(path, keys)
    with closing(Store(path)) as store, store.transaction() as tx:
        for key in keys:
            assert tx.replay(f"owner/{key}", "f") == replace(
                idempotency(f"owner/{key}"), response=key
            )
        assert tx.replay("k", "f") is None
    with closing(sqlite3.connect(path)) as db:
        (made,) = db.execute(
            "SELECT sql FROM sqlite_schema WHERE name = 'idempotency'"
        ).fetchone()
        assert "PRIMARY KEY" in made and "STRICT" in made
        assert db.execute("SELECT count(*) FROM idempotency").fetchone() == (len(keys),)


def test_newer_schema_is_refused_before_anything_changes(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE meta (install_id, schema_version, added_later)")
        db.execute("INSERT INTO meta VALUES ('future', ?, 'x')", (SCHEMA_VERSION + 1,))
    with pytest.raises(NewerSchema, match=f"schema {SCHEMA_VERSION + 1}"):
        Store(path)
    with closing(sqlite3.connect(path)) as db:
        tables = "SELECT name FROM sqlite_schema WHERE type = 'table'"
        assert db.execute(tables).fetchall() == [("meta",)]


def test_idempotency_rows_are_kept_7_days(store):
    kept = idempotency("kept", NOW - timedelta(days=7))
    expired = idempotency("expired", kept.created_at - timedelta(microseconds=1))
    with store.transaction() as tx:
        tx.remember(kept)
        tx.remember(expired)
        tx.purge_idempotency(NOW)
        assert tx.replay("kept", "f") == kept
        assert tx.replay("expired", "f") is None


def test_fingerprint_is_sha256_of_method_path_and_body():
    shasum = "3812611a3868f6bda27c5bb2eb242c6251f4c2c4874d24d79e4ecb9dad41b14a"
    assert fingerprint("POST", "/v1/machines", b"{}") == shasum
    assert fingerprint("POST", "/a", b"b") != fingerprint("POST", "/ab", b"")


def test_taken_name_is_refused_until_its_machine_is_deleted(store):
    with pytest.raises(Refused) as refused, store.transaction() as tx:
        tx.insert_machine(replace(machine("m_2"), name="m-1"))
    assert refused.value.code is HttpErrorCode.NAME_TAKEN
    with store.transaction() as tx:
        tx.insert_machine(machine("m_2"))
    with pytest.raises(Refused) as refused, store.transaction() as tx:
        tx.write_machine(replace(tx.machine("m_2"), name="m-1"))
    assert refused.value.code is HttpErrorCode.NAME_TAKEN
    with store.transaction() as tx:
        tx.write_machine(replace(tx.machine("m_1"), state="deleted"))
        tx.insert_machine(replace(machine("m_3"), name="m-1"))


@pytest.mark.parametrize("name", ["m-1", "free"])
def test_machine_id_collision_is_not_a_taken_name(store, name):
    with pytest.raises(Refused) as refused, store.transaction() as tx:
        tx.insert_machine(replace(machine(), name=name))
    assert refused.value.code is HttpErrorCode.INTERNAL


@pytest.mark.parametrize(
    "state, owner", [("succeeded", "m_1"), ("running", "m_1"), ("running", "m_2")]
)
def test_operation_id_collision_is_not_an_active_conflict(store, state, owner):
    with store.transaction() as tx:
        tx.insert_operation(operation(state=state, machine_id=owner))
    with pytest.raises(Refused) as refused, store.transaction() as tx:
        tx.insert_operation(operation())
    assert refused.value.code is HttpErrorCode.INTERNAL


def test_readers_return_rows_as_written(store):
    running = operation("op_run", state="running")
    later = NOW + timedelta(seconds=1)
    queued = operation("op_wait", machine_id="m_2", enqueued_at=later)
    ended = operation("op_end", machine_id="m_3", state="succeeded")
    with store.transaction() as tx:
        tx.insert_machine(replace(machine("m_2"), state="deleted"))
        for each in (queued, running, ended):
            tx.insert_operation(each)
    with store.transaction() as tx:
        assert tx.operation("op_end") == ended
        assert [m.id for m in tx.machines()] == ["m_1", "m_2"]
        assert tx.active_operations() == [running, queued]


def exec_row(number):
    return t.Exec(
        id=f"ex_{number:04}", machine_id="m_1", command="true", exit_code=None,
        timed_out=False, duration_ms=0, started_at=datetime.now(UTC),
    )  # fmt: skip


def test_a_machine_keeps_its_newest_200_exec_records(tmp_path):
    store = Store(tmp_path / "db")
    for number in range(203):
        with store.records() as tx:
            tx.begin_exec(replace(exec_row(number), exit_code=0))
    with store.transaction() as tx:
        rows = tx.execs("m_1")
    assert (len(rows), rows[0].id, rows[-1].id) == (200, "ex_0202", "ex_0003")
    store.close()


def test_a_command_still_running_keeps_its_record_past_200(tmp_path):
    store = Store(tmp_path / "db")
    with store.records() as tx:
        tx.begin_exec(exec_row(0))
    for number in range(1, 203):
        with store.records() as tx:
            tx.begin_exec(replace(exec_row(number), exit_code=0))
    with store.transaction() as tx:
        assert [row.id for row in tx.open_execs()] == ["ex_0000"]
    store.close()


def test_no_commit_syncs_the_disk_and_a_flush_does_once(tmp_path):
    store, synced = Store(tmp_path / "db"), []
    store._fsync_wal = lambda: synced.append(store._written)
    for opened in (store.records, store.transaction):
        with opened() as tx:
            pragma = tx._conn.execute
            assert pragma("PRAGMA synchronous").fetchone()[0] == 1
            assert pragma("PRAGMA wal_autocheckpoint").fetchone()[0] == 0
    with store.records() as tx:
        tx.begin_exec(exec_row(0))
    asyncio.run(store.flush())
    assert synced == []
    with store.transaction() as tx:
        tx.insert_machine(machine())
    with store.transaction() as tx:
        tx.write_machine(tx.machine("m_1"))

    async def twice():
        await asyncio.gather(store.flush(), store.flush(1))

    asyncio.run(twice())
    asyncio.run(store.flush())
    assert synced == [2]
    store.close()


class Overlapped:
    """The checkpointer, with a commit landing past what each unlocked pass can see."""

    def __init__(self, store, path):
        self.store, self.real = store, store._checkpointer
        self.reader = sqlite3.connect(path)

    def execute(self, sql):
        if self.store._lock._is_owned():
            return self.real.execute(sql)
        self.reader.execute("BEGIN")
        self.reader.execute("SELECT count(*) FROM machines").fetchone()
        with self.store.transaction() as tx:
            tx.write_machine(tx.machine("m_1"))
        try:
            return self.real.execute(sql)
        finally:
            self.reader.commit()


@pytest.mark.parametrize("overlapped", [False, True])
def test_the_wal_is_reused_under_sustained_writes(tmp_path, monkeypatch, overlapped):
    monkeypatch.setattr("hostbox.store.store.WAL_FRAMES", 128)
    store = Store(tmp_path / "db")
    with store.transaction() as tx:
        tx.insert_machine(machine())
    if overlapped:
        store._checkpointer = Overlapped(store, tmp_path / "db")
    salts, sizes = set(), []
    for _ in range(300):
        with store.transaction() as tx:
            tx.write_machine(tx.machine("m_1"))
        store._checkpoint()
        salts.add(store._wal.read_bytes()[16:24])
        sizes.append(store._wal.stat().st_size)
    assert max(sizes) < 200 * (4096 + 24), sizes[::50]
    assert len(salts) > 100 if not overlapped else len(salts) > 2
    if overlapped:
        store._checkpointer.reader.close()
        store._checkpointer = store._checkpointer.real
    store.close()


def test_the_migration_to_schema_5_records_no_maker_for_a_token(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    second_schema(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(MIGRATIONS[3][0])
        db.execute("UPDATE meta SET schema_version = 4")
        old = ("tok_1", "old", "own", None, 4, "s", NOW.isoformat(), None, None, None)
        db.execute("INSERT INTO tokens VALUES (?,?,?,?,?,?,?,?,?,?)", old)
    with closing(Store(path)) as store, store.transaction() as tx:
        assert store.meta.schema_version == SCHEMA_VERSION
        assert tx.token_by_ref("old").made_by is None


def test_the_migration_to_schema_6_records_no_runtime(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    second_schema(path)
    with closing(sqlite3.connect(path)) as db, db:
        for version in (3, 4):
            for statement in MIGRATIONS[version]:
                db.execute(statement)
        db.execute("UPDATE meta SET schema_version = 5")
    with closing(Store(path)) as store:
        assert store.meta.schema_version == SCHEMA_VERSION == 10
        assert (store.meta.install_id, store.meta.runtime) == (str(UUID(int=1)), None)
        store.record_runtime("docker")
    with closing(Store(path)) as store:
        assert store.meta.runtime == "docker"


def test_an_operation_keeps_its_first_and_last_calls_and_counts_the_rest(store):
    with store.transaction() as tx:
        tx.insert_operation(operation())
        for n in range(1, 25):
            tx.add_steps("op_1", [[{"step": "boot", "ms": n}, {"step": "agent"}]])
        tx.add_steps("op_1", [[{"step": "disk"}], [{"step": "boot"}]])
        steps = tx.operation("op_1").steps
    twice = lambda calls: [c for c in calls for _ in "ab"]  # noqa: E731
    head, tail = twice(range(1, STEPS_KEPT + 1)), twice(range(27 - STEPS_KEPT, 25))
    assert [s.get("call") for s in steps] == [*head, None, *tail, 25, 26]
    assert steps[2 * STEPS_KEPT] == {"step": "left_out", "calls": 26 - 2 * STEPS_KEPT}
