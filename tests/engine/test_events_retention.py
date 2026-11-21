"""Retention of `events`, as ops.md#retention-of-events states it."""

import asyncio
from datetime import datetime, timedelta

import pytest
from test_reaper import ended, rows, serving, up

from hostbox.store import store as kept
from hostbox.store.store import Store, _encode

DAY, WEEK = timedelta(hours=24), timedelta(days=7)
FOREVER = {"idleAction": "none", "maxRunMinutes": -1}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def newest(store):
    return rows(store, "SELECT coalesce(max(seq), 0) FROM events")[0][0]


def dated(store, since, at):
    """Moves the rows after `since` to `at`: the API stamps them with real time."""
    with store.transaction():
        sql = "UPDATE events SET at = ? WHERE seq > ?"
        store._conn.execute(sql, (_encode(at), since))


def table(store):
    sql = "SELECT seq, at FROM events ORDER BY seq"
    return [(seq, datetime.fromisoformat(at)) for seq, at in rows(store, sql)]


def ended_ok(client, response):
    assert response.status_code == 202, response.text
    assert ended(client, response.json()["id"])["state"] == "succeeded"


def trimmed(client, day):
    """Retention as the reaper's ticks apply it `day` days on. The clock moves
    only here, so a tick of the reaper's own loop never sees rows not yet dated."""
    client.clock.by = timedelta(days=day)
    while asyncio.run(client.app.state.reaper.trim()):
        pass


def churn(client, cycles, day):
    for n in range(cycles):
        name = f"c{day}-{n}"
        id = up(client, name)["id"]
        ran = client.post(f"/v1/machines/{id}/exec", json={"cmd": "true"})
        assert ran.status_code == 200, ran.text
        gone = client.delete(f"/v1/machines/{id}", headers={"X-Confirm-Delete": name})
        ended_ok(client, gone)


def test_churn_past_the_window_stays_bounded_and_the_counts_hold(store, monkeypatch):
    monkeypatch.setattr(kept, "EVENTS_KEPT", 100)
    monkeypatch.setattr(kept, "EVENTS_BATCH", 7)
    with serving(store) as client:
        up(client, "live", **FOREVER)
        for day in range(1, 12):
            now, since = client.clock() + timedelta(days=day), newest(store)
            churn(client, 16 if day == 11 else 3, day)
            dated(store, since, now)
            with store.transaction() as tx:  # yesterday's is 25 hours old now
                at = now - timedelta(hours=1)
                tx.append_event(at, "orphan_instance", {"instance": "i_x"})
            before, top = table(store), newest(store)
            trimmed(client, day)

            young = {seq for seq, at in before if at >= now - DAY}
            capped = {seq for seq, at in before if seq > top - 100 and at >= now - WEEK}
            assert {seq for seq, _ in table(store)} == young | capped
            assert len(table(store)) <= max(100, len(young))
            pool = client.get("/v1/pool").json()
            assert pool["orphans"]["instances24h"] == 1
            assert pool["invariantViolations"] == 0
            assert pool["machines"]["running"] == 1
            client.clock.by = timedelta()
        assert len(young) > 100 and len(table(store)) == len(young)


def test_a_long_lived_chatty_machine_keeps_its_last_7_days(store):
    with serving(store) as client:
        id = up(client, "chatty", **FOREVER)["id"]
        written = {}
        for day in range(1, 11):
            now, since = client.clock() + timedelta(days=day), newest(store)
            for _ in range(2):
                ended_ok(client, client.post(f"/v1/machines/{id}/stop", json={}))
                ended_ok(client, client.post(f"/v1/machines/{id}/start"))
            dated(store, since, now)
            written |= {seq: day for seq, _ in table(store) if seq > since}
            trimmed(client, day)
            client.clock.by = timedelta()

        assert {seq for seq, _ in table(store)} == {
            seq for seq, day in written.items() if day > 10 - 7
        }  # day 3's rows are 7 days and a few milliseconds old
        last = rows(
            store,
            "SELECT data FROM events WHERE kind = 'machine_state' "
            "AND machine_id = ? ORDER BY seq DESC LIMIT 1",
            id,
        )[0][0]
        assert last == '{"state":"running"}'
        assert client.get(f"/v1/machines/{id}").json()["state"] == "running"


def test_a_clock_set_back_leaves_no_gap_in_what_is_kept(store):
    now = datetime.fromisoformat("2026-01-10T00:00:00+00:00")
    stamps = (now - WEEK + timedelta(seconds=1), now - WEEK - timedelta(seconds=1), now)
    with store.transaction():
        for seq, at in enumerate(stamps, 1):
            sql = "INSERT INTO events (seq, at, kind, data) VALUES (?, ?, 'x', '{}')"
            store._conn.execute(sql, (seq, _encode(at)))
    with store.transaction() as tx:
        assert tx.trim_events(now) == 0
    assert [seq for seq, _ in table(store)] == [1, 2, 3]
