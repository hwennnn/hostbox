import asyncio
import json
from contextlib import contextmanager
from datetime import UTC, datetime

import pytest
from cli_rig import Rig
from test_lifecycle_contract import serving
from test_queue import done, ended, machine_id, post, queued

from hostbox.api import watch
from hostbox.client.client import Client
from hostbox.domain import types as t
from hostbox.store.store import Store

STOPPED = {"desiredState": "stopped"}


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def hostbox(tmp_path):
    rig = Rig(tmp_path).up()
    yield Client(rig.url, (tmp_path / ".hostbox/token").read_text())
    rig.stop()


def pool(client):
    return client.get("/v1/pool").json()


def stopped(client, store, name):
    return machine_id(store, ended(client, post(client, name, **STOPPED))["id"])


def test_pool_counts_match_store(store):
    with serving(store, slots=2) as client:
        done(client, post(client, "a"))
        done(client, post(client, "b", vcpus=2))
        queued(client, post(client, "c"))
        queued(client, post(client, "d", priority="interactive"))
        ended(client, post(client, "e", **STOPPED))
        answer = pool(client)
    with store.transaction() as tx:
        slots = tx.slots()
    assert answer["slots"] == {
        "held": len(slots), "maxInstances": 2, "vcpuBudget": 4, "memBudgetMiB": 2048,
        "memReservedMiB": sum(s.mem_mib for s in slots),
        "vcpusReserved": sum(s.vcpus for s in slots),
    }  # fmt: skip
    assert answer["slots"]["vcpusReserved"] == 3
    assert answer["queue"].pop("oldestWaitSeconds") >= 0
    assert answer["queue"] == {"interactive": 1, "batch": 1}
    assert answer["machines"] == {
        "running": 2, "starting": 2, "stopped": 1, "suspended": 0, "error": 0,
    }  # fmt: skip
    assert answer["orphans"] == {
        "instances24h": 0, "disks": 0, "snapshots": 0, "foreign": 0, "bytes": 0,
    }  # fmt: skip
    assert answer["invariantViolations"] == 0
    assert answer["disk"].pop("measuredAt") <= answer["lastReconcileAt"]
    assert answer["disk"] == {"usedGiB": 0, "templatesGiB": 0, "budgetGiB": 20}
    assert answer["draining"] is False
    assert answer["lastReconcileAt"].endswith("Z")
    assert answer["lastLoadRun"] is None


def test_invariant_counter_sees_a_planted_violation(store):
    with serving(store) as client:
        id = stopped(client, store, "a")
        assert pool(client)["invariantViolations"] == 0
        slot = t.Slot(
            machine_id=id, instance_id="i_planted", vcpus=1, mem_mib=512,
            acquired_at=datetime.now(UTC),
        )  # fmt: skip
        with store.transaction() as tx:
            tx.acquire_slot(slot, client.app.state.host.budget)
        assert pool(client)["invariantViolations"] == 1


def test_invariant_counter_sees_what_only_the_runtime_knows(store):
    with serving(store) as client:
        id = stopped(client, store, "a")
        client.portal.call(client.app.state.runtime.remove_disk, id)
        client.post("/v1/admin/reap")
        assert pool(client)["invariantViolations"] == 1
        client.post("/v1/admin/reap")
        assert pool(client)["invariantViolations"] == 0
        assert pool(client)["machines"]["error"] == 1


@contextmanager
def stream(hostbox, headers=None, **params):
    sent = {"headers": headers or {}, "params": params}
    with hostbox._http.stream("GET", "/v1/events/stream", **sent) as response:
        yield response


def frames(lines, count):
    found, frame = [], {}
    for line in lines:
        name, _, value = line.partition(": ")
        if name in ("event", "data"):
            frame[name] = value
        if len(frame) == 2:
            found.append(frame)
            frame = {}
        if len(found) == count:
            return found
    return found


def made(hostbox, *names):
    for name in names:
        hostbox.create({"name": name} | STOPPED)


def seq_of(frame):
    return json.loads(frame["data"])["seq"]


def test_event_stream_resumes_from_last_id(hostbox):
    made(hostbox, "a", "b")
    with stream(hostbox, {"Last-Event-ID": "0"}) as response:
        assert response.headers["content-type"].startswith("text/event-stream")
        first, second = frames(response.iter_lines(), 2)
    assert first["event"] == "machine_state"
    with stream(hostbox, {"Last-Event-ID": str(seq_of(first))}) as response:
        assert frames(response.iter_lines(), 1) == [second]


def test_event_stream_without_an_id_starts_at_now(hostbox):
    hostbox.settle(hostbox.create({"name": "a"} | STOPPED))  # Its events are all in.
    with stream(hostbox) as response:
        lines = response.iter_lines()
        head = int(next(lines).removeprefix("id: "))
        made(hostbox, "b")
        frame = frames(lines, 1)[0]
    assert seq_of(frame) > head
    assert json.loads(frame["data"])["machineId"] == hostbox.machine("b")["id"]


def test_event_stream_answers_for_one_machine(hostbox):
    made(hostbox, "a", "b")
    with stream(hostbox, {"Last-Event-ID": "0"}, machineId="b") as response:
        frame = frames(response.iter_lines(), 1)[0]
    assert json.loads(frame["data"])["machineId"] == hostbox.machine("b")["id"]


def test_event_stream_passes_a_full_batch_of_other_machines(store, monkeypatch):
    monkeypatch.setattr(watch, "BATCH", 2)
    with store.transaction() as tx:
        for machine in ("other", "other", "other", "mine"):
            tx.append_event(datetime.now(UTC), "orphan_disk", {}, machine)

    async def first_frame():
        return await anext(f async for f in watch.feed(store, 0, "mine") if "data" in f)

    assert '"seq": 4' in asyncio.run(asyncio.wait_for(first_frame(), 5))


@pytest.mark.parametrize("given", ["x", "-1", "1" * 40])
def test_event_stream_refuses_a_bad_id(hostbox, given):
    with stream(hostbox, {"Last-Event-ID": given}) as response:
        response.read()
        assert response.status_code == 400
