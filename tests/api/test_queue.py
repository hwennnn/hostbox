import asyncio
import json
import threading
import time
from dataclasses import replace
from datetime import timedelta

import pytest
from test_lifecycle_contract import TEMPLATES, code, poll, serving

from hostbox.api import routes, wire
from hostbox.api.watch import frame
from hostbox.bench.load import earliest, order
from hostbox.domain import types as t
from hostbox.domain.capabilities import Capabilities
from hostbox.engine import converger
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store, Transaction

MILLISECOND = timedelta(milliseconds=1)

BIG = {"vcpus": 2, "memMiB": 2048}
HALF = {"memMiB": 1024}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def post(client, name, **body):
    response = client.post("/v1/machines", json={"name": name, **body})
    assert response.status_code == 202, response.text
    return response.json()["id"]


def queued(client, id):
    return poll(client, id, lambda op: op["phase"] == "waiting_for_slot")


def ended(client, id):
    return poll(client, id, lambda op: op["state"] in ("succeeded", "failed"))


def done(client, id):
    return poll(client, id, lambda op: op["state"] == "succeeded")


def machine_id(store, operation_id):
    with store.transaction() as tx:
        return tx.operation(operation_id).machine_id


def slots_held(store):
    with store.transaction() as tx:
        return len(tx.slots())


def test_ten_creates_two_slots_run_two_at_a_time(store):
    with serving(store, slots=2) as client:
        names = [f"m{i}" for i in range(10)]
        ids = dict(zip(names, (post(client, name) for name in names), strict=True))
        for first in range(0, 10, 2):
            running, rest = names[first : first + 2], names[first + 2 :]
            for name in running:
                assert done(client, ids[name])["machine"]["state"] == "running"
            ops = [queued(client, ids[name]) for name in rest]
            assert [op["queuePosition"] for op in ops] == list(
                range(1, len(rest) + 1)
            )
            assert slots_held(store) == 2
            for name in running:
                client.post(f"/v1/machines/{name}/stop")
        calls = client.app.state.runtime.calls
    launched = [a["spec"].machine_id for n, a in calls if n == "ensure_instance"]
    assert launched == [machine_id(store, ids[name]) for name in names]


def test_position_is_null_once_the_operation_does_not_wait(store):
    with serving(store, slots=1) as client:
        assert done(client, post(client, "a"))["queuePosition"] is None
        waiting = post(client, "b")
        assert queued(client, waiting)["queuePosition"] == 1
        client.post("/v1/machines/a/stop")
        assert done(client, waiting)["queuePosition"] is None


def test_an_operation_that_does_not_wait_is_not_ranked(store, monkeypatch):
    with serving(store, slots=1) as client:
        succeeded = post(client, "a")
        done(client, succeeded)
        superseded, waiting = post(client, "b"), post(client, "c")
        queued(client, superseded), queued(client, waiting)
        client.delete("/v1/machines/b", headers={"X-Confirm-Delete": "b"})
        assert ended(client, superseded)["error"]["code"] == "superseded"
        state = client.app.state
    ranked, rank = [], Transaction.queue_position

    def counted(tx, id):
        ranked.append(id)
        return rank(tx, id)

    monkeypatch.setattr(Transaction, "queue_position", counted)
    with store.transaction() as tx:
        gone, waiter = tx.operation(superseded), tx.operation(waiting)
        assert gone.phase is t.OperationPhase.WAITING_FOR_SLOT
        for op in (tx.operation(succeeded), gone):
            assert wire.operation(state, tx, op)["queuePosition"] is None
        for at in (t.OperationState.QUEUED, t.OperationState.RUNNING):
            for phase in {None, *t.OperationPhase} - {gone.phase}:
                op = replace(waiter, state=at, phase=phase)
                assert tx.write_operation(op)
                assert wire.operation(state, tx, op)["queuePosition"] is None
    assert ranked == []


@pytest.mark.parametrize("at", [t.OperationState.QUEUED, t.OperationState.RUNNING])
def test_a_waiting_operation_is_ranked_until_its_slot_is_granted(store, at):
    with serving(store, slots=1) as client:
        done(client, post(client, "a"))
        ids = [post(client, "b"), post(client, "c")]
        for id in ids:
            queued(client, id)
        state = client.app.state

    def positions(tx):
        ops = [tx.operation(id) for id in ids]
        assert {(op.state, op.phase) for op in ops} == {
            (at, t.OperationPhase.WAITING_FOR_SLOT)
        }
        return [wire.operation(state, tx, op)["queuePosition"] for op in ops]

    with store.transaction() as tx:
        for id in ids:
            tx.write_operation(replace(tx.operation(id), state=at))
        assert positions(tx) == [1, 2]
        first = tx.operation(ids[0])
        slot = t.Slot(
            machine_id=first.machine_id, instance_id=t.InstanceId("i_granted"),
            vcpus=1, mem_mib=512, acquired_at=first.updated_at,
        )  # fmt: skip
        room = t.Budget(max_instances=2, mem_budget_mib=99_999, vcpu_budget=99)
        assert tx.acquire_slot(slot, room)
        assert positions(tx) == [None, 1]


def test_interactive_is_first_in_the_queue(store):
    with serving(store, slots=1) as client:
        done(client, post(client, "a"))
        old = post(client, "old")
        queued(client, old)
        new = post(client, "new", priority="interactive")
        assert queued(client, new)["queuePosition"] == 1
        assert queued(client, old)["queuePosition"] == 2
        client.post("/v1/machines/a/stop")
        assert done(client, new)["machine"]["name"] == "new"
        assert client.get(f"/v1/operations/{old}").json()["queuePosition"] == 1


def test_deleting_the_head_of_the_queue_lets_the_next_one_in(store):
    with serving(store) as client:
        done(client, post(client, "a"))
        big = post(client, "big", **BIG)
        queued(client, big)
        small = post(client, "small")
        assert queued(client, small)["queuePosition"] == 2
        client.delete("/v1/machines/big", headers={"X-Confirm-Delete": "big"})
        assert done(client, small)["machine"]["state"] == "running"
        assert client.get(f"/v1/operations/{big}").json()["queuePosition"] is None


def test_a_large_machine_is_not_passed_by_a_younger_small_one(store):
    with serving(store) as client:
        done(client, post(client, "a"))
        big = post(client, "big", **BIG)
        queued(client, big)
        small = post(client, "small")
        queued(client, small)
        assert slots_held(store) == 1
        client.post("/v1/machines/a/stop")
        assert done(client, big)["machine"]["name"] == "big"
        assert queued(client, small)["queuePosition"] == 1


def names(client):
    return [m["name"] for m in client.get("/v1/machines").json()["machines"]]


def test_fail_fast_answers_no_capacity_and_makes_nothing(store):
    with serving(store, slots=1) as client:
        done(client, post(client, "a", failFast=True))
        refused = client.post("/v1/machines", json={"name": "b", "failFast": True})
        assert code(refused) == (503, "no_capacity")
        error = refused.json()["error"]
        assert (error["retryable"], error["retryAfterSeconds"]) == (True, 30)
        assert refused.headers["Retry-After"] == "30"
        assert error["message"] == "no room for it now: 1 of 1 slots are held"
        assert names(client) == ["a"]


def test_fail_fast_says_what_is_short_in_the_pool_s_numbers(store):
    runtime = FakeRuntime(Capabilities(False, False, False, False, 7),
                          store.meta.install_id, templates=TEMPLATES)  # fmt: skip
    with serving(store, runtime=runtime, slots=10, mem=4096) as client:
        done(client, post(client, "a", memMiB=2048))
        refused = client.post(
            "/v1/machines", json={"name": "b", "memMiB": 2048, "failFast": True}
        )
        assert code(refused) == (503, "no_capacity")
        pool = client.get("/v1/pool").json()["slots"]
        free = pool["memBudgetMiB"] - pool["memReservedMiB"]
        assert refused.json()["error"]["message"] == (
            "no room for it now: it reserves 2055 MiB of memory (memMiB 2048 and 7 "
            f"for the runtime), and {free} of {pool['memBudgetMiB']} MiB are free"
        )
        assert (free, pool["held"], pool["maxInstances"]) == (2041, 1, 10)
        assert names(client) == ["a"]


def test_fail_fast_counts_a_create_still_making_its_disk(store):
    with serving(store, slots=1) as client:
        client.app.state.runtime.faults.fail_next.add("ensure_disk")
        post(client, "a")
        refused = client.post("/v1/machines", json={"name": "b", "failFast": True})
        assert code(refused) == (503, "no_capacity")


def test_fail_fast_does_not_pass_the_queue(store):
    with serving(store) as client:
        done(client, post(client, "a"))
        queued(client, post(client, "big", **BIG))
        refused = client.post("/v1/machines", json={"name": "b", "failFast": True})
        assert code(refused) == (503, "no_capacity")
        assert refused.json()["error"]["message"] == (
            "no room for it now: machines waiting in the queue go first, though the "
            "pool has room for it alone"
        )


def test_fail_fast_on_a_stopped_create_needs_no_slot(store):
    with serving(store, slots=0) as client:
        made = post(client, "a", failFast=True, desiredState="stopped")
        assert done(client, made)["machine"]["state"] == "stopped"


def test_a_full_queue_answers_quota_exceeded_and_makes_nothing(store):
    with serving(store, slots=1, max_queue=1) as client:
        done(client, post(client, "a"))
        waiter = post(client, "b")
        queued(client, waiter)
        refused = client.post("/v1/machines", json={"name": "c"})
        assert code(refused) == (429, "quota_exceeded")
        assert refused.json()["error"]["retryable"] is True
        assert sorted(names(client)) == ["a", "b"]
        client.delete("/v1/machines/b", headers={"X-Confirm-Delete": "b"})
        ended(client, waiter)
        assert client.post("/v1/machines", json={"name": "c"}).status_code == 202


def test_a_machine_that_gets_a_slot_at_once_is_not_in_the_queue(store):
    with serving(store, slots=1, max_queue=0) as client:
        done(client, post(client, "a"))
        refused = client.post("/v1/machines", json={"name": "b"})
        assert code(refused) == (429, "quota_exceeded")


def test_a_full_queue_refuses_a_start_and_leaves_the_machine(store):
    with serving(store, slots=1, max_queue=1) as client:
        done(client, post(client, "s", desiredState="stopped"))
        done(client, post(client, "a"))
        queued(client, post(client, "b"))
        refused = client.post("/v1/machines/s/start")
        assert code(refused) == (429, "quota_exceeded")
        assert client.get("/v1/machines/s").json()["state"] == "stopped"


@pytest.mark.parametrize("action, setup", [
    ("start", ("stop",)), ("resume", ("suspend",)),
])  # fmt: skip
def test_a_machine_too_big_for_a_smaller_pool_is_refused(store, action, setup):
    with serving(store) as client:
        done(client, post(client, "big", **HALF))
        runtime = client.app.state.runtime
        done(client, client.post(f"/v1/machines/big/{setup[0]}").json()["id"])
    with serving(store, runtime, mem=512) as client:
        refused = client.post(f"/v1/machines/big/{action}")
        assert code(refused) == (400, "spec_not_allowed")
        assert "memMiB" in refused.text


def test_a_queued_machine_that_no_longer_fits_frees_the_queue(store):
    with serving(store, slots=1) as client:
        done(client, post(client, "a"))
        runtime = client.app.state.runtime
        big, small = post(client, "big", **HALF), post(client, "small")
        queued(client, big)
        queued(client, small)
    with serving(store, runtime, slots=1, mem=512) as client:
        failed = ended(client, big)
        assert failed["error"]["code"] == "start_failed"
        machine = client.get("/v1/machines/big").json()
        assert (machine["state"], machine["lastError"]["code"]) == (
            "stopped", "start_failed",
        )  # fmt: skip
        assert queued(client, small)["queuePosition"] == 1
        client.post("/v1/machines/a/stop")
        assert done(client, small)["machine"]["state"] == "running"


def test_a_queued_resume_that_no_longer_fits_ends_stopped(store):
    with serving(store, slots=1) as client:
        done(client, post(client, "big", **HALF))
        runtime = client.app.state.runtime
        done(client, client.post("/v1/machines/big/suspend").json()["id"])
        done(client, post(client, "a"))
        resume = client.post("/v1/machines/big/resume").json()["id"]
        queued(client, resume)
    with serving(store, runtime, slots=1, mem=512) as client:
        assert ended(client, resume)["error"]["code"] == "resume_failed"
        assert client.get("/v1/machines/big").json()["state"] == "stopped"


def test_a_running_machine_is_left_alone_when_the_pool_shrinks(store):
    with serving(store) as client:
        done(client, post(client, "big", **HALF))
        runtime = client.app.state.runtime
    with serving(store, runtime, mem=512) as client:
        assert client.get("/v1/machines/big").json()["state"] == "running"
        assert slots_held(store) == 1


def test_a_launch_that_holds_its_slot_finishes_when_the_pool_shrinks(store):
    with serving(store) as client:
        runtime = client.app.state.runtime
        runtime.faults.fail_next.add("ensure_instance")
        made = post(client, "big", **HALF)
        poll(client, made, lambda op: op["phase"] == "launching")
    with serving(store, runtime, mem=512) as client:
        assert done(client, made)["machine"]["state"] == "running"


RESTS = [("start", "stopped"), ("resume", "suspended")]


@pytest.mark.parametrize(("ask", "rests"), RESTS)
def test_a_revoke_with_a_stop_ends_a_wait_where_the_machine_was(store, ask, rests):
    with serving(store, slots=1) as client:
        value = client.post("/v1/admin/tokens", json={"name": "a"}).json()["token"]
        agent = {"Authorization": f"Bearer {value}"}
        made = {"name": "q"}

        def mine(path, **body):
            answer = client.post(path, json=body or None, headers=agent)
            return answer.json()["id"]

        if ask == "resume":
            done(client, mine("/v1/machines", **made))
            done(client, mine("/v1/machines/q/suspend"))
        done(client, post(client, "a"))
        waiting = mine("/v1/machines", **made) if ask == "start" else mine(
            "/v1/machines/q/resume"
        )
        queued(client, waiting)
        body = {"stopMachines": True}
        assert client.request("DELETE", "/v1/admin/tokens/a", json=body).is_success
        assert ended(client, waiting)["error"]["code"] == "superseded"
        done(client, client.post("/v1/machines/a/stop").json()["id"])
        assert client.post("/v1/admin/reap").json()["reaper"]["actions"] == []
        machine = poll_machine(client, "q", lambda m: m["state"] == rests)
        assert machine["desiredState"] == rests and slots_held(store) == 0
        calls = client.app.state.runtime.calls
    launched = [a["spec"].machine_id for n, a in calls if n == "ensure_instance"]
    assert launched.count(machine["id"]) == (ask == "resume")


def poll_machine(client, name, reached):
    for _ in range(500):
        machine = client.get(f"/v1/machines/{name}").json()
        if reached(machine):
            return machine
    pytest.fail(f"machine did not get there: {machine}")


def test_a_revoked_resume_keeps_its_image_through_a_failed_listing(store):
    with serving(store, slots=1) as client:
        value = client.post("/v1/admin/tokens", json={"name": "a"}).json()["token"]
        agent = {"Authorization": f"Bearer {value}"}

        def mine(path, **body):
            return client.post(path, json=body or None, headers=agent).json()["id"]

        done(client, mine("/v1/machines", name="q"))
        done(client, mine("/v1/machines/q/suspend"))
        done(client, post(client, "a"))
        queued(client, mine("/v1/machines/q/resume"))
        runtime = client.app.state.runtime
        runtime.faults.fail_next.add("list_instances")
        body = {"stopMachines": True}
        assert client.request("DELETE", "/v1/admin/tokens/a", json=body).is_success
        machine = rested(client, "q")
        assert (machine["state"], machine["desiredState"]) == ("suspended",) * 2
        images = asyncio.run(runtime.list_images())
        assert [i.machine_id for i in images] == [machine["id"]]


def rested(client, name):
    """Past the converger's backoff, which sleeps for real."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        machine = client.get(f"/v1/machines/{name}").json()
        if machine["state"] in ("stopped", "suspended"):
            return machine
        time.sleep(0.05)
    pytest.fail(f"machine did not rest: {machine}")


@pytest.mark.parametrize("held_ms", [0, 50])
def test_each_joining_and_grant_is_an_event_in_order_with_its_wait(
    store, monkeypatch, held_ms
):
    """A wait runs from enqueued_at, which a create takes before its commit, so a
    first create whose commit is held, as on a loaded host, waits that much more
    than a later one that waits behind it in the queue."""
    acted, first = routes.acted, [held_ms]

    async def held(*args, **kwargs):
        await asyncio.sleep(first.pop() / 1000 if first else 0)
        return await acted(*args, **kwargs)

    monkeypatch.setattr(routes, "acted", held)
    with serving(store, slots=1) as client:
        ops = [post(client, name) for name in ("g0", "g1", "g2")]
        for id in ops:
            assert ended(client, id)["state"] == "succeeded"
            machine = machine_id(store, id)
            confirm = {"X-Confirm-Delete": machine}
            assert client.delete(f"/v1/machines/{machine}", headers=confirm).is_success
    with store.transaction() as tx:
        rows = tx.events_after(0, 1000)
        enqueued = {id: tx.operation(id).enqueued_at for id in ops}
    grants = [e for e in rows if e.kind == "slot_granted"]
    joined = [e for e in rows if e.kind == "slot_wanted"]
    assert sorted(e.operation_id for e in joined) == sorted(ops)
    assert all({e.operation_id: e.seq for e in joined}[g.operation_id] < g.seq
               for g in grants)  # fmt: skip
    assert [e.operation_id for e in grants] == ops
    assert [e.machine_id for e in grants] == [machine_id(store, id) for id in ops]
    assert all(isinstance(e.data["waitMs"], int) for e in grants)
    assert all(e.data["waitMs"] == (e.at - enqueued[e.operation_id]) // MILLISECOND
               for e in grants)  # fmt: skip
    assert grants[0].data["waitMs"] >= held_ms


def test_an_operation_joins_the_queue_once_across_a_restart(store):
    with serving(store, slots=1) as client:
        done(client, post(client, "g0"))
        waiter = post(client, "g1")
        queued(client, waiter)
    with serving(store, slots=1) as client:
        ended(client, waiter)
    with store.transaction() as tx:
        rows = tx.events_after(0, 1000)
    assert [e.operation_id for e in rows if e.kind == "slot_wanted"].count(waiter) == 1


def judged(store, sent: list[tuple[str, str]]):
    """Grant order as `make load-queue` reads it from `GET /v1/events/stream`."""
    with store.transaction() as tx:
        rows = [json.loads(frame(e).split("data: ")[1]) for e in tx.events_after(0, 99)]
    seqs = [{id: e["seq"] for id, e in earliest(rows, k).items()}
            for k in ("slot_wanted", "slot_granted")]  # fmt: skip
    sent = [(machine_id(store, op), kind) for op, kind in sent]
    return order(sent, *seqs, [id for id, _ in sent])


def test_a_machine_still_making_its_disk_is_not_yet_waiting_for_a_slot(store):
    runtime = FakeRuntime(Capabilities(False, False, False, False, 0),
                          store.meta.install_id, templates=TEMPLATES)  # fmt: skip
    make, blocked, release = runtime.ensure_disk, threading.Event(), threading.Event()

    async def slow(id, size, source):
        if not blocked.is_set():
            blocked.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        await make(id, size, source)

    runtime.ensure_disk = slow
    with serving(store, runtime=runtime, slots=2) as client:
        first = post(client, "slow")
        assert blocked.wait(2)
        second = post(client, "fast")
        done(client, second)
        assert client.get(f"/v1/operations/{first}").json()["phase"] == "making_disk"
        release.set()
        done(client, first)
    assert judged(store, [(first, "batch"), (second, "batch")]) == (0, 0)


def arrival_order(waiting, slots, budget):
    """Grants in the order operations were sent, interactive or not."""
    room = budget.max_instances - len(slots)
    return sorted((w.operation for w in waiting), key=lambda o: o.enqueued_at)[:room]


@pytest.mark.parametrize(("admit", "found"), [(None, (0, 0)), (arrival_order, (1, 0))])
def test_a_batch_grant_while_an_interactive_one_waits_is_counted(
    store, monkeypatch, admit, found
):
    if admit:
        monkeypatch.setattr(converger, "admit", admit)
    with serving(store, slots=1) as client:
        held = post(client, "held")
        done(client, held)
        batch = post(client, "b")
        interactive = post(client, "i", priority="interactive")
        queued(client, batch), queued(client, interactive)
        first, then = ("b", "i") if admit else ("i", "b")
        for gone, granted in (("held", first), (first, then)):
            client.delete(f"/v1/machines/{gone}", headers={"X-Confirm-Delete": gone})
            done(client, {"b": batch, "i": interactive}[granted])
    sent = [(held, "batch"), (batch, "batch"), (interactive, "interactive")]
    assert judged(store, sent) == found
