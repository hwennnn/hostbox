"""Retention of `operations`, as ops.md#retention-of-operations states it."""

import asyncio
import time
from datetime import datetime, timedelta

import pytest
from test_events_retention import FOREVER, ended_ok
from test_reaper import ended, rows, serving, up

from hostbox.store import store as kept
from hostbox.store.store import Store

WEEK = timedelta(days=7)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def table(store, id):
    sql = """SELECT id, type, state, created_at, updated_at FROM operations
             WHERE machine_id = ? ORDER BY created_at"""
    return [
        (op, kind, state, datetime.fromisoformat(made), datetime.fromisoformat(ended))
        for op, kind, state, made, ended in rows(store, sql, id)
    ]


def trimmed(client):
    """Ticks of the reaper until its pass over `operations` has come round."""
    reaper = client.app.state.reaper
    asyncio.run(reaper.trim())
    while reaper._operations_after:
        asyncio.run(reaper.trim())


def wanted(store, id, now):
    ops = table(store, id)
    run = [op for op, kind, *_ in ops if kind in ("create", "start", "resume")][-1:]
    return (
        {op for op, *_, at in ops if at >= now - WEEK}
        | {op for op, *_ in ops[-kept.OPERATIONS_KEPT :]}
        | {op for op, _, state, *_ in ops if state in ("queued", "running")}
        | set(run)
    )


def test_a_machine_cycled_for_months_keeps_a_bounded_history(store, monkeypatch):
    monkeypatch.setattr(kept, "OPERATIONS_KEPT", 10)
    monkeypatch.setattr(kept, "OPERATIONS_BATCH", 7)
    with serving(store) as client:
        cycled = up(client, "cycled", **FOREVER)["id"]
        quiet = up(client, "quiet", **FOREVER)["id"]
        ended_ok(client, client.post(f"/v1/machines/{quiet}/stop", json={}))
        allow = {"mode": "allowlist", "hosts": ["example.org"]}
        busy = up(client, "busy", egress=allow, **FOREVER)["id"]
        for n in range(12):
            egress = allow | {"hosts": [f"h{n}.example.org"]}
            patched = client.patch(f"/v1/machines/{busy}", json={"egress": egress})
            assert patched.status_code == 200, patched.text
            done = ended(client, patched.json()["operationId"])
            assert done["state"] == "succeeded", done
        first = [op for op, *_ in table(store, cycled)]
        for day in range(1, 121):
            client.clock.by = timedelta(days=day)
            for _ in range(2):
                ended_ok(client, client.post(f"/v1/machines/{cycled}/stop", json={}))
                ended_ok(client, client.post(f"/v1/machines/{cycled}/start"))
            before = {id: wanted(store, id, client.clock()) for id in (cycled, busy)}
            trimmed(client)
            for id, keep in before.items():
                assert {op for op, *_ in table(store, id)} == keep
            assert len(table(store, cycled)) <= 4 * 8 + 1

        assert len(table(store, quiet)) == 2
        start = [op for op, kind, *_ in table(store, busy) if kind == "create"]
        assert len(table(store, busy)) == 10 + len(start)
        assert client.get(f"/v1/machines/{busy}").json()["state"] == "running"
        gone = client.get(f"/v1/operations/{first[0]}")
        assert (gone.status_code, gone.json()["error"]["code"]) == (404, "not_found")
        asked = {"machineId": cycled, "limit": 100}
        listed = client.get("/v1/operations", params=asked)
        assert [op["id"] for op in listed.json()["operations"]] == [
            op for op, *_ in reversed(table(store, cycled))
        ]
        pool = client.get("/v1/pool").json()
        assert pool["invariantViolations"] == 0


def test_an_operation_still_active_stays_however_old(store, monkeypatch):
    monkeypatch.setattr(kept, "OPERATIONS_KEPT", 1)
    now = datetime.fromisoformat("2026-03-01T00:00:00+00:00")
    with store.transaction() as tx:
        for n, state in enumerate(("succeeded", "failed", "running", "succeeded")):
            at = kept._encode(now - timedelta(days=30 - n))
            tx._conn.execute(
                """INSERT INTO operations (id, machine_id, type, state, trigger,
                   priority, enqueued_at, created_at, updated_at)
                   VALUES (?, 'm_1', 'stop', ?, 'api', 'interactive', ?, ?, ?)""",
                (f"op_{n}", state, at, at, at),
            )
    with store.transaction() as tx:
        assert tx.trim_operations(now, 0) == (2, 0)
    assert [r[0] for r in rows(store, "SELECT id FROM operations")] == ["op_2", "op_3"]


def test_one_batch_stays_short_however_long_one_machine_has_run(store):
    """50,000 settings changes since one start: each row's keep check must not
    walk the machine's history back to that start."""
    now = datetime.fromisoformat("2026-03-01T00:00:00+00:00")
    old = now - timedelta(days=30)

    def op(n, kind):
        at = kept._encode(old + timedelta(seconds=n))
        return (f"op_{n:06}", kind, at, at, at)

    history = [op(0, "create")] + [op(n, "update_egress") for n in range(1, 50_000)]
    with store.transaction() as tx:
        tx._conn.executemany(
            """INSERT INTO operations (id, machine_id, type, state, trigger,
               priority, enqueued_at, created_at, updated_at)
               VALUES (?, 'm_1', ?, 'succeeded', 'api', 'interactive', ?, ?, ?)""",
            history,
        )
    with store.transaction() as tx:
        went = time.perf_counter()
        gone, after = tx.trim_operations(now, 0)
        took = time.perf_counter() - went
    assert (gone, after) == (kept.OPERATIONS_BATCH - 1, kept.OPERATIONS_BATCH)
    assert took < 0.1, f"one batch took {took * 1000:.0f} ms"
