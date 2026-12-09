import asyncio
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from rig import Rig, bounded

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.types import Budget, Idempotency, Template
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.reaper import Reaper
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

AUTH = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
BASE = Template(id="base", version="1", digest="sha", desktop=False, min_mem_mib=256)


class Ahead:
    def __init__(self):
        self.by = timedelta()

    def __call__(self):
        return datetime.now(UTC) + self.by


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


@contextmanager
def serving(store, slots=4):
    clock = Ahead()
    runtime = FakeRuntime(
        Capabilities(True, False, False, False, 0),
        store.meta.install_id,
        templates=(BASE,),
    )
    budget = Budget(max_instances=slots, mem_budget_mib=2048, vcpu_budget=4)
    host = Host(budget=budget)
    app = create_app(store, runtime, host, "hbo_t", now=clock)
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as client:
        client.event_hooks["request"] = [keyed]
        client.clock = clock
        yield client


def keyed(request):
    if request.method != "GET":
        request.headers.setdefault("Idempotency-Key", uuid4().hex)


def poll(client, id, reached):
    for _ in range(500):
        operation = client.get(f"/v1/operations/{id}").json()
        if reached(operation):
            return operation
    pytest.fail(f"operation did not get there: {operation}")


def ended(client, id):
    return poll(client, id, lambda op: op["state"] in ("succeeded", "failed"))


def queued(client, id):
    return poll(client, id, lambda op: op["phase"] == "waiting_for_slot")


def post(client, name, **body):
    response = client.post("/v1/machines", json={"name": name, **body})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def up(client, name, **body):
    done = ended(client, post(client, name, **body))
    assert done["state"] == "succeeded", done
    return done["machine"]


def get(client, name):
    return client.get(f"/v1/machines/{name}").json()


def reap(client):
    response = client.post("/v1/admin/reap")
    assert response.status_code == 200, response.text
    return response.json()["reaper"]


def graces(client):
    calls = client.app.state.runtime.calls
    return [args["grace_seconds"] for name, args in calls if name == "destroy_instance"]


def test_idle_machine_is_stopped(store):
    with serving(store) as client:
        up(client, "a", idleAfterSeconds=60)
        client.clock.by = timedelta(seconds=30)
        assert reap(client)["actions"] == []
        client.clock.by = timedelta(seconds=61)
        (action,) = reap(client)["actions"]
        assert (action["type"], action["trigger"]) == ("stop", "idle")
        stopped = ended(client, action["operationId"])
        assert stopped["trigger"] == "idle"
        machine = stopped["machine"]
        assert machine["state"] == "stopped"
        assert machine["autoStoppedAt"] is not None
        assert machine["slotHeld"] is False
        assert graces(client) == [10]
        assert reap(client)["actions"] == []


def test_an_idle_suspend_keeps_memory_and_says_so(store):
    with serving(store) as client:
        up(client, "a", idleAfterSeconds=60, idleAction="suspend")
        client.clock.by = timedelta(seconds=61)
        (action,) = reap(client)["actions"]
        assert action["type"] == "suspend"
        machine = ended(client, action["operationId"])["machine"]
        assert machine["state"] == "suspended"
        assert machine["autoStoppedAt"] is not None


def test_maximum_runtime_stops_a_busy_machine(store):
    with serving(store) as client:
        up(client, "a", maxRunMinutes=1, idleAction="none")
        client.clock.by = timedelta(seconds=61)
        (action,) = reap(client)["actions"]
        assert action["trigger"] == "max_run"
        assert ended(client, action["operationId"])["machine"]["state"] == "stopped"


def test_a_stop_by_the_reaper_lets_the_queue_in(store):
    with serving(store, slots=1) as client:
        up(client, "a", idleAfterSeconds=60)
        waiter = post(client, "b")
        queued(client, waiter)
        client.clock.by = timedelta(seconds=61)
        reap(client)
        assert ended(client, waiter)["machine"]["state"] == "running"


@bounded
async def test_machine_touched_after_read_is_left_alone(rig):
    await rig.play(T.CREATE)
    assert rig.machine().state is S.RUNNING
    rig.clock.at += timedelta(hours=1)
    plans = Reaper(rig.store, rig.runtime, rig.converger, now=rig.clock.now).look()
    assert [plan.machine.id for plan in plans] == ["m_1"]

    rig.reboot()
    await rig.tick()
    assert rig.machine().last_error_code is Why.INSTANCE_LOST
    await rig.play(T.START)
    assert rig.machine().state is S.RUNNING

    fresh = rig.machine()
    reaper = Reaper(rig.store, rig.runtime, rig.converger, now=rig.clock.now)
    report = await reaper.act(plans)
    await rig.converger.settle()
    assert report == {"actions": [], "staleWrites": 1}
    assert rig.machine() == fresh
    assert [i.machine_id for i in await rig.runtime.list_instances()] == ["m_1"]
    await rig.check_rules()


def test_lease_keeps_it_awake(store):
    with serving(store) as client:
        up(client, "a", idleAfterSeconds=60, maxRunMinutes=-1)
        held = client.put("/v1/machines/a/activity-leases/l1", json={"ttlSeconds": 300})
        assert held.status_code == 200, held.text
        assert held.json()["leaseId"] == "l1"
        client.clock.by = timedelta(seconds=299)
        assert reap(client)["actions"] == []
        client.clock.by = timedelta(seconds=300 + 59)
        assert reap(client)["actions"] == []
        client.clock.by = timedelta(seconds=300 + 61)
        (action,) = reap(client)["actions"]
        assert action["trigger"] == "idle"


def test_a_released_lease_restarts_the_idle_period(store):
    with serving(store) as client:
        up(client, "a", idleAfterSeconds=60)
        client.put("/v1/machines/a/activity-leases/l1", json={"ttlSeconds": 3600})
        released = client.delete("/v1/machines/a/activity-leases/l1")
        assert released.status_code == 204
        client.clock.by = timedelta(seconds=59)
        assert reap(client)["actions"] == []
        client.clock.by = timedelta(seconds=61)
        assert len(reap(client)["actions"]) == 1


def test_delete_deadline_applies_while_queued(store):
    with serving(store, slots=1) as client:
        up(client, "a", idleAction="none")
        doomed = post(client, "doomed", deleteAfterSeconds=60)
        queued(client, doomed)
        behind = post(client, "behind")
        queued(client, behind)
        client.clock.by = timedelta(seconds=61)
        (action,) = reap(client)["actions"]
        assert (action["type"], action["trigger"]) == ("delete", "delete_at")
        assert ended(client, action["operationId"])["state"] == "succeeded"
        replaced = ended(client, doomed)
        assert (replaced["state"], replaced["error"]["code"]) == (
            "failed",
            "superseded",
        )
        assert get(client, "doomed")["state"] == "deleted"
        assert get(client, "a")["state"] == "running"
        assert client.get(f"/v1/operations/{behind}").json()["queuePosition"] == 1


def test_a_deadline_delete_frees_the_slot_for_the_queue(store):
    with serving(store, slots=1) as client:
        up(client, "a", idleAction="none", deleteAfterSeconds=60)
        waiter = post(client, "b")
        queued(client, waiter)
        client.clock.by = timedelta(seconds=61)
        reap(client)
        assert ended(client, waiter)["machine"]["state"] == "running"
        assert get(client, "a")["state"] == "deleted"
        counted = 'hostbox_reaper_actions_total{trigger="delete_at"} 1.0'
        assert counted in client.get("/metrics").text


def test_a_moved_deadline_is_left_alone(store):
    with serving(store) as client:
        up(client, "a", idleAction="none", deleteAfterSeconds=60)
        client.clock.by = timedelta(seconds=61)
        reaper = client.app.state.reaper
        plans = reaper.look()
        changed = client.patch("/v1/machines/a", json={"deleteAfterSeconds": 0})
        assert changed.status_code == 200
        stale = {"actions": [], "staleWrites": 1}
        assert client.portal.call(reaper.act, plans) == stale
        assert get(client, "a")["state"] == "running"
        assert "hostbox_reaper_stale_writes_total 1.0" in client.get("/metrics").text


def test_a_year_of_silence_deletes_nothing(store):
    with serving(store) as client:
        up(client, "a", idleAfterSeconds=60)
        client.clock.by = timedelta(days=365)
        assert [a["type"] for a in reap(client)["actions"]] == ["stop"]
        assert reap(client)["actions"] == []
        client.clock.by = timedelta(days=3650)
        assert reap(client)["actions"] == []
        assert get(client, "a")["state"] in ("stopping", "stopped")


def tombstone(client, name):
    up(client, name)
    gone = client.delete(f"/v1/machines/{name}", headers={"X-Confirm-Delete": name})
    assert ended(client, gone.json()["id"])["state"] == "succeeded"
    return get(client, name)["id"], gone.json()["id"]


def aged(store, id, days, now):
    with store.transaction() as tx:
        row = tx.machine(id)
        assert tx.write_machine(replace(row, updated_at=now - timedelta(days=days)))


def remember(store, key, days, now):
    with store.transaction() as tx:
        tx.remember(Idempotency(
            key=key, fingerprint="f", status=200, response="{}",
            created_at=now - timedelta(days=days),
        ))  # fmt: skip


def rows(store, sql, *args):
    """On the store's reader: the app's writer thread uses its own connection."""
    with store.read() as tx:
        return tx._conn.execute(sql, args).fetchall()


def test_purge_removes_keys_and_tombstones_after_7_days(store):
    with serving(store) as client:
        young, young_op = tombstone(client, "young")
        old, old_op = tombstone(client, "old")
        live = up(client, "live", desiredState="stopped")["id"]
        now = datetime.now(UTC)
        aged(store, young, 6, now)
        aged(store, old, 8, now)
        aged(store, live, 8, now)
        remember(store, "six", 6, now)
        remember(store, "eight", 8, now)
        with store.transaction() as tx:
            tx.append_event(now, "machine.deleted", {}, machine_id=old)
            ran = "INSERT INTO execs VALUES ('ex_1', ?, 'true', 0, 0, 1, ?)"
            store._conn.execute(ran, (old, now.isoformat()))

        client.portal.call(client.app.state.reaper.purge)

        assert client.get(f"/v1/machines/{young}").json()["state"] == "deleted"
        assert client.get(f"/v1/operations/{young_op}").status_code == 200
        gone = client.get(f"/v1/machines/{old}")
        assert (gone.status_code, gone.json()["error"]["code"]) == (404, "not_found")
        assert client.get(f"/v1/operations/{old_op}").status_code == 404
        assert client.get(f"/v1/machines/{live}").json()["state"] == "stopped"
        keys = {row["key"] for row in rows(store, "SELECT key FROM idempotency")}
        assert "six" in keys and "eight" not in keys
        assert rows(store, "SELECT 1 FROM operations WHERE machine_id = ?", old) == []
        assert rows(store, "SELECT 1 FROM execs WHERE machine_id = ?", old) == []
        logged = """SELECT 1 FROM events
                    WHERE kind = 'machine.deleted' AND machine_id = ?"""
        assert len(rows(store, logged, old)) == 1

        client.portal.call(client.app.state.reaper.purge)
        assert client.get(f"/v1/machines/{young}").status_code == 200


def test_drain_stops_every_machine_and_refuses_starts(store):
    with serving(store, slots=2) as client:
        up(client, "off", desiredState="stopped")
        up(client, "a", idleAction="none")
        up(client, "b", idleAction="none")
        waiter = post(client, "waiter")
        queued(client, waiter)

        answered = client.post("/v1/admin/drain")
        assert answered.status_code == 200, answered.text
        assert answered.json()["draining"] is True
        assert client.get("/v1/host").json()["draining"] is True

        failed = ended(client, waiter)
        assert (failed["state"], failed["error"]["code"]) == (
            "failed", "host_unavailable",
        )  # fmt: skip
        assert failed["error"]["retryable"] is True
        for name in ("a", "b"):
            machine = settled(client, name)
            assert machine["state"] == "stopped"
            assert machine["autoStoppedAt"] is None
        assert get(client, "waiter")["state"] == "stopped"
        assert graces(client) == [10, 10]
        stops = client.get("/v1/operations").json()["operations"]
        triggers = {op["trigger"] for op in stops if op["type"] == "stop"}
        assert triggers == {"shutdown"}

        for refused in (
            client.post("/v1/machines/off/start"),
            client.post("/v1/machines", json={"name": "new"}),
        ):
            assert refused.status_code == 503, refused.text
            error = refused.json()["error"]
            assert (error["code"], error["retryable"]) == ("host_unavailable", True)
        assert get(client, "off")["state"] == "stopped"
        up(client, "cold", desiredState="stopped")

        ended_drain = client.post("/v1/admin/drain", json={"resume": True})
        assert ended_drain.json()["draining"] is False
        started = client.post("/v1/machines/off/start")
        assert ended(client, started.json()["id"])["machine"]["state"] == "running"


def settled(client, name):
    for _ in range(500):
        machine = get(client, name)
        if machine["operationId"] is None:
            return machine
    pytest.fail(f"{name} did not settle: {machine}")


def test_a_queued_resume_keeps_its_memory_through_a_drain(store):
    with serving(store, slots=1) as client:
        up(client, "a", idleAction="none")
        slept = client.post("/v1/machines/a/suspend")
        assert ended(client, slept.json()["id"])["machine"]["state"] == "suspended"
        up(client, "b", idleAction="none")
        waiter = client.post("/v1/machines/a/resume").json()["id"]
        queued(client, waiter)

        client.post("/v1/admin/drain")
        assert settled(client, "b")["state"] == "stopped"
        assert get(client, "a")["state"] == "resuming"
        assert get(client, "a")["slotHeld"] is False

        client.post("/v1/admin/drain", json={"resume": True})
        machine = ended(client, waiter)["machine"]
        assert machine["state"] == "running"
        assert machine["runtime"]["processesPreserved"] is True


def test_a_second_drain_is_harmless(store):
    with serving(store) as client:
        up(client, "a", idleAction="none")
        assert client.post("/v1/admin/drain").json()["draining"] is True
        assert client.post("/v1/admin/drain").json()["draining"] is True
        assert settled(client, "a")["state"] == "stopped"


@bounded
async def test_the_loop_purges_hourly_and_outlives_a_bad_tick(rig):
    reaper = Reaper(
        rig.store, rig.runtime, rig.converger, now=rig.clock.now, sleep=rig.clock.sleep
    )
    purges, ticks = [], []

    async def purge():
        purges.append(1)

    async def tick():
        ticks.append(1)
        if len(ticks) == 1:
            raise RuntimeError("one bad tick")
        if len(ticks) == 245:
            raise asyncio.CancelledError

    reaper.purge, reaper.reap = purge, tick
    with pytest.raises(asyncio.CancelledError):
        await reaper.run()
    assert len(purges) == 2
    assert set(rig.clock.naps) == {15}
