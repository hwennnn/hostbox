"""A stream whose `Last-Event-ID` retention has passed: api.md, the events routes."""

from datetime import UTC, datetime, timedelta

from hostbox.store.store import _encode


def first_line(rig, cursor):
    sent = {"Last-Event-ID": str(cursor)}
    with rig.http.stream("GET", "/v1/events/stream", headers=sent) as response:
        assert response.status_code == 200
        return next(response.iter_lines())


def test_a_cursor_retention_passed_resumes_at_the_oldest_kept_row(fake):
    store, now = fake.store, datetime.now(UTC)
    with store.transaction() as tx:
        old = _encode(now - timedelta(days=8))
        store._conn.execute("UPDATE events SET at = ?", (old,))
        for n in range(3):
            tx.append_event(now, "probe", {"n": n})
        while tx.trim_events(now):
            pass
        oldest = store._conn.execute("SELECT min(seq) FROM events").fetchone()[0]
    assert oldest > 2

    assert first_line(fake, 1) == f"id: {oldest - 1}"
    got = fake.client.wait_events(1, None, 0)
    assert [(e["seq"], e["kind"]) for e in got["events"]] == [
        (oldest + n, "probe") for n in range(3)
    ]
    assert first_line(fake, oldest) == f"id: {oldest}"
    assert len(fake.client.wait_events(oldest, None, 0)["events"]) == 2
