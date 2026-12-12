import asyncio
import json
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256

import pytest
from cli_rig import Rig
from test_lifecycle_contract import serving
from test_queue import done, ended, machine_id, post, queued

from hostbox.api import watch
from hostbox.api.wire import stamp
from hostbox.client.client import Client
from hostbox.domain import types as t
from hostbox.store.store import Store

STOPPED = {"desiredState": "stopped"}
EPOCH = datetime(2026, 11, 20, tzinfo=UTC)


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
    assert answer["outsidePool"] == {"snapshots": 0, "failed": []}
    assert answer["disk"].pop("measuredAt") <= answer["lastReconcileAt"]
    # Five machines on the default 5 GiB disk, queued ones too, as a create admits.
    assert answer["disk"] == {
        "usedGiB": 0, "heldGiB": 25, "templatesGiB": 0, "budgetGiB": 20,
    }  # fmt: skip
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


def test_outside_pool_shows_a_token_only_its_own_and_no_host_detail(store):
    row = t.Snapshot(
        id="sn_mine", name="mine", machine_id="m_1", template_id="base",
        template_version="1", disk_gib=1, size_bytes=5, created_at=EPOCH,
        state=t.SnapshotState.READY, token_id="tok_probe",
    )  # fmt: skip
    with store.transaction() as tx:
        tx.insert_token(t.Token(
            id="tok_probe", name="probe", scope=t.TokenScope.OWN, machine_id=None,
            max_machines=4, sha256=sha256(b"hba_probe").hexdigest(), created=EPOCH,
            expires=None, last_used=None, revoked=None,
        ))  # fmt: skip
        tx.insert_snapshot(row)
        tx.insert_snapshot(replace(row, id="sn_x", name="theirs", token_id="tok_x"))
    later, why = EPOCH + timedelta(hours=1), "/private/snapshots/sn_x is another's"
    with serving(store) as client:
        rec = client.app.state.reconciler
        rec.unpooled = {"sn_mine", "sn_x"}
        rec.unmoved = dict.fromkeys(rec.unpooled, (later, why, "not_own_volume"))
        owner = pool(client)["outsidePool"]
        agent = {"Authorization": "Bearer hba_probe"}
        agent = client.get("/v1/pool", headers=agent).json()["outsidePool"]
    assert owner["snapshots"] == agent["snapshots"] == 2
    assert [f["reason"] for f in owner["failed"]] == [why, why]
    assert agent["failed"] == [{
        "id": "sn_mine", "name": "mine", "reasonCode": "not_own_volume",
        "nextTryAt": stamp(later),
    }]  # fmt: skip


def test_older_holders_are_counted_for_all_and_named_for_the_owner(store):
    with store.transaction() as tx:
        tx.insert_token(t.Token(
            id="tok_probe", name="probe", scope=t.TokenScope.OWN, machine_id=None,
            max_machines=4, sha256=sha256(b"hba_probe").hexdigest(), created=EPOCH,
            expires=None, last_used=None, revoked=None,
        ))  # fmt: skip
    with serving(store) as client:
        assert pool(client)["olderHolders"] == {"count": 0, "names": []}
        names = ["hostbox-hold-base-0123456789ab", "hostbox-hold-dev-ba9876543210"]
        client.app.state.runtime.older_holders = names
        owner = pool(client)["olderHolders"]
        agent = {"Authorization": "Bearer hba_probe"}
        agent = client.get("/v1/pool", headers=agent).json()["olderHolders"]
    assert owner == {"count": 2, "names": names}
    assert agent == {"count": 2}


def test_old_guest_agents_are_counted_for_all_and_named_to_who_reads_them(store):
    with store.transaction() as tx:
        tx.insert_token(t.Token(
            id="tok_probe", name="probe", scope=t.TokenScope.OWN, machine_id=None,
            max_machines=4, sha256=sha256(b"hba_probe").hexdigest(), created=EPOCH,
            expires=None, last_used=None, revoked=None,
        ))  # fmt: skip
    with serving(store) as client:
        assert pool(client)["oldAgents"] == {"count": 0, "machines": []}
        ids = [machine_id(store, done(client, post(client, n))["id"]) for n in "ab"]
        with store.read() as tx:
            a, b = (tx.machine(id) for id in ids)
        client.app.state.runtime.old_agents = {
            a.instance_id: ("clock", "reseed"), b.instance_id: ("clock",),
            "i_gone": ("clock",),
        }  # fmt: skip
        owner = pool(client)["oldAgents"]

        class Reclaimed(dict):  # as a delete on another thread, between two looks
            def __contains__(self, key):
                return super().__contains__(key) and (self.pop(key) or True)

        was = client.app.state.runtime.old_agents
        client.app.state.runtime.old_agents = Reclaimed(was)
        assert pool(client)["oldAgents"] == owner
        client.app.state.runtime.old_agents = was
        agent = {"Authorization": "Bearer hba_probe"}
        agent = client.get("/v1/pool", headers=agent).json()["oldAgents"]
    assert owner == {"count": 2, "machines": [
        {"id": a.id, "name": "a", "lacks": ["clock", "reseed"]},
        {"id": b.id, "name": "b", "lacks": ["clock"]},
    ]}  # fmt: skip
    assert agent == {"count": 2, "machines": []}


def test_huge_pages_say_the_host_setting_and_name_machines_to_the_owner(store):
    with store.transaction() as tx:
        tx.insert_token(t.Token(
            id="tok_probe", name="probe", scope=t.TokenScope.OWN, machine_id=None,
            max_machines=4, sha256=sha256(b"hba_probe").hexdigest(), created=EPOCH,
            expires=None, last_used=None, revoked=None,
        ))  # fmt: skip
    with serving(store) as client:
        assert pool(client)["hugePages"] == {"host": None, "machines": []}
        ids = [machine_id(store, done(client, post(client, n))["id"]) for n in "ba"]
        with store.read() as tx:
            b, a = (tx.machine(id) for id in ids)
        backed = {a.instance_id: (500 * 2**20, 510 * 2**20), b.instance_id: (0, 2**28),
                  "i_gone": (0, 2**20)}  # fmt: skip
        client.app.state.runtime.huge_pages = lambda: ("madvise", backed)
        owner = pool(client)["hugePages"]
        agent = {"Authorization": "Bearer hba_probe"}
        agent = client.get("/v1/pool", headers=agent).json()["hugePages"]
    assert owner == {"host": "madvise", "machines": [
        {"id": a.id, "name": "a", "hugeMiB": 500, "rssMiB": 510},
        {"id": b.id, "name": "b", "hugeMiB": 0, "rssMiB": 256},
    ]}  # fmt: skip
    assert agent == {"host": "madvise"}
