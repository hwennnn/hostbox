import random
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest
from test_store import NOW, machine, operation

from hostbox.store.store import SCHEMA_VERSION, Store

TOKENS = ("tok_a", "tok_b", None)
STATES = ("queued", "running", "succeeded", "failed")
# The listing as it read before operations recorded their machine's maker.
BY_MACHINE = """SELECT o.id FROM operations AS o
    WHERE (?1 IS NULL OR o.machine_id = ?1) AND (?5 IS NULL OR EXISTS (
        SELECT 1 FROM machines AS m WHERE m.id = o.machine_id AND m.token_id = ?5))
    AND (?2 IS NULL OR o.state = ?2) AND (?3 IS NULL OR o.rowid < ?3)
    ORDER BY o.rowid DESC LIMIT ?4"""


def history(store: Store, seed: int) -> None:
    """Machines of two tokens and the owner, operations asked by anyone, some
    removed as retention does, and some machines purged with theirs."""
    rng = random.Random(seed)
    ids = [f"m_{n}" for n in range(8)]
    with store.transaction() as tx:
        for id in ids:
            tx.insert_machine(replace(machine(id), token_id=rng.choice(TOKENS)))
        for n in range(80):
            on = rng.choice(ids)
            state = rng.choice(STATES[2:] if tx.active_operation(on) else STATES)
            asked = replace(operation(f"op_{n:03}", machine_id=on), state=state)
            tx.insert_operation(replace(asked, token_id=rng.choice(TOKENS)))
        for n in rng.sample(range(80), 15):
            tx._conn.execute("DELETE FROM operations WHERE id = ?", (f"op_{n:03}",))
        for id in rng.sample(ids, 2):
            old = NOW - timedelta(days=8)
            gone = replace(tx.machine(id), state="deleted", updated_at=old)
            tx.write_machine(gone)
        tx.purge_tombstones(NOW)


def seventh_schema(path, fill) -> None:
    """A database as schema 7 made it, with what fill wrote."""
    with closing(Store(path)) as store:
        fill(store)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP INDEX operations_of_maker")
        db.execute("ALTER TABLE operations DROP COLUMN maker")
        db.execute("UPDATE meta SET schema_version = 7")


@pytest.mark.parametrize("seed", range(4))
@pytest.mark.parametrize("made", ["fresh", "migrated"])
def test_a_page_holds_what_it_held_when_read_by_the_machine(tmp_path, seed, made):
    path = tmp_path / "hostbox.sqlite3"
    if made == "migrated":
        seventh_schema(path, lambda store: history(store, seed))
    with closing(Store(path)) as store:
        if made == "fresh":
            history(store, seed)
        conn = store._conn
        rowids = [r for (r,) in conn.execute("SELECT rowid FROM operations")]
        machines = [None, "m_gone", *(f"m_{n}" for n in range(8))]
        befores = [None, max(rowids) + 1, *random.Random(seed).sample(rowids, 4)]
        mines = [None, "tok_a", "tok_b", "tok_never"]
        combos = product(machines, (None, *STATES), befores, (1, 3, 100), mines)
        with store.transaction() as tx:
            for asked in combos:
                page = [o.id for o in tx.operation_page(*asked)]
                machine_id, state, before, limit, mine = asked
                args = (machine_id, state, before, limit, mine)
                assert page == [i for (i,) in conn.execute(BY_MACHINE, args)], asked


def made_and_asked(store: Store) -> None:
    """The asker of an operation is not its maker, and one machine is gone."""
    with store.transaction() as tx:
        for id, token in (("m_a", "tok_a"), ("m_owner", None), ("m_b", "tok_b")):
            tx.insert_machine(replace(machine(id), token_id=token))
        ended = operation("op_a", machine_id="m_a", state="failed")
        for op in (
            ended, operation("op_by_owner", machine_id="m_a"),
            operation("op_owner", machine_id="m_owner", token_id="tok_a"),
            operation("op_b", machine_id="m_b"),
        ):  # fmt: skip
            tx.insert_operation(op)
        tx._conn.execute("DELETE FROM machines WHERE id = 'm_b'")


def test_the_migration_to_schema_8_records_each_operations_maker(tmp_path):
    path = tmp_path / "hostbox.sqlite3"
    seventh_schema(path, made_and_asked)
    with closing(Store(path)) as store, store.transaction() as tx:
        assert store.meta.schema_version == SCHEMA_VERSION == 10
        assert tx._conn.execute("SELECT count(*) FROM batches, runs").fetchone()[0] == 0
        made = "SELECT id, maker FROM operations ORDER BY rowid"
        assert [tuple(r) for r in tx._conn.execute(made)] == [
            ("op_a", "tok_a"), ("op_by_owner", "tok_a"), ("op_owner", None),
            ("op_b", None),
        ]  # fmt: skip
        page = tx.operation_page(None, None, None, 10, mine="tok_a")
        assert [o.id for o in page] == ["op_by_owner", "op_a"]
        tx.insert_machine(replace(machine("m_new"), token_id="tok_a"))
        tx.insert_operation(operation("op_new", machine_id="m_new"))
        page = tx.operation_page(None, None, None, 10, mine="tok_a")
        assert [o.id for o in page] == ["op_new", "op_by_owner", "op_a"]


def test_a_page_of_a_token_walks_its_own_rows_in_order(tmp_path):
    """Neither sorted nor read through another token's rows."""
    with closing(Store(tmp_path / "hostbox.sqlite3")) as store:
        plans = []
        sql = []
        store._conn.set_trace_callback(sql.append)
        with store.transaction() as tx:
            for state in (None, "failed"):
                tx.operation_page(None, state, 7, 10, mine="tok_a")
            tx.operation_page("m_1", None, 7, 10, mine="tok_a")
        store._conn.set_trace_callback(None)
        for each in [s for s in sql if s.lstrip().startswith("SELECT")]:
            plan = store._conn.execute(f"EXPLAIN QUERY PLAN {each}").fetchall()
            plans.append([line for *_, line in plan])
    for plan in plans[:2]:
        assert plan == [
            "SEARCH o USING INDEX operations_of_maker (maker=? AND rowid<?)"
        ]
    assert plans[2][0].startswith("SEARCH o USING INDEX operations_of_machine")
