"""A page goes on from its cursor's position after retention removed that row."""

from datetime import datetime, timedelta

from test_operations_retention import store, table, trimmed  # noqa: F401
from test_reaper import aged, rows, serving, tombstone, up

from hostbox.store import store as kept


def ids(client, path, **params):
    response = client.get(path, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_operations_go_on_past_a_cursor_retention_removed(store, monkeypatch):  # noqa: F811
    monkeypatch.setattr(kept, "OPERATIONS_KEPT", 10)
    with serving(store) as client:
        machine = up(client, "m")["id"]
        old = datetime.now().astimezone() - timedelta(days=30)
        with store.transaction() as tx:
            for n in range(40):
                at = kept._encode(old + timedelta(minutes=n))
                state = "running" if n == 5 else "succeeded"
                tx._conn.execute(
                    """INSERT INTO operations (id, machine_id, type, state, trigger,
                       priority, enqueued_at, created_at, updated_at)
                       VALUES (?, ?, 'stop', ?, 'api', 'interactive', ?, ?, ?)""",
                    (f"op_{n:02}", machine, state, at, at, at),
                )
        first = ids(client, "/v1/operations", limit=20)
        assert first["operations"][-1]["id"] == "op_20"
        by_id = ids(client, "/v1/operations", limit=5, cursor="op_20")["operations"]
        trimmed(client)

        assert not rows(store, "SELECT 1 FROM operations WHERE id = 'op_20'")
        rest = ids(client, "/v1/operations", cursor=first["nextCursor"])
        create = [op for op, kind, *_ in table(store, machine) if kind == "create"]
        assert [op["id"] for op in rest["operations"]] == ["op_05", *create]
        assert rest["nextCursor"] is None
        assert [op["id"] for op in by_id] == [f"op_{n:02}" for n in range(19, 14, -1)]
        gone = client.get("/v1/operations", params={"cursor": "op_20"})
        assert (gone.status_code, gone.json()["error"]["code"]) == (400, "bad_request")
        assert "cursor" in gone.json()["error"]["message"]


def test_tombstones_go_on_past_a_cursor_the_purge_removed(store):  # noqa: F811
    with serving(store) as client:
        made = [tombstone(client, name)[0] for name in ("a", "b", "c")]
        up(client, "live")
        first = ids(client, "/v1/machines", state="deleted", limit=1)
        assert [m["id"] for m in first["machines"]] == [made[2]]
        aged(store, made[2], 8, datetime.now().astimezone())
        client.portal.call(client.app.state.reaper.purge)

        rest = ids(client, "/v1/machines", state="deleted", cursor=first["nextCursor"])
        assert [m["id"] for m in rest["machines"]] == [made[1], made[0]]
