import asyncio
import time
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from test_lifecycle_contract import poll

from hostbox.api.app import create_app
from hostbox.daemon import FAKE_TEMPLATE, host_from
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

TOKEN = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
CREATE = {"desiredState": "stopped", "persistentDiskGiB": 1}


def key(name):
    return TOKEN | {"Idempotency-Key": name}


@pytest.fixture
def served(tmp_path):
    store = Store(tmp_path / "hostbox.sqlite3")
    caps = Capabilities(False, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=(FAKE_TEMPLATE,))
    host = host_from({"limits": {"disk_budget_gib": 1}})
    with TestClient(create_app(store, runtime, host, "hbo_t"), headers=TOKEN) as client:
        yield client, runtime
    store.close()


def using(runtime, used):
    async def measure_disks():
        return {"m_gone": used}

    runtime.measure_disks = measure_disks


def succeeded_after_a_retry(operation):
    time.sleep(0.01)
    return operation["state"] == "succeeded"


def measure(client):
    client.app.state.reconciler.measured_at = None
    assert client.post("/v1/admin/reap").status_code == 200


def test_a_create_past_the_budget_is_refused_and_not_retryable(served):
    client, runtime = served
    using(runtime, 2**30 + 1)
    measure(client)
    answer = client.post("/v1/machines", json=CREATE, headers=key("a"))
    assert answer.status_code == 429, answer.text
    error = answer.json()["error"]
    assert (error["code"], error["retryable"]) == ("quota_exceeded", False)
    assert "disk" in error["message"]


def test_at_the_budget_a_create_still_goes(served):
    client, runtime = served
    using(runtime, 2**30)
    measure(client)
    assert client.post("/v1/machines", json=CREATE, headers=key("a")).status_code == 202


def test_a_freed_disk_opens_the_budget_at_the_next_measurement(served):
    client, runtime = served
    using(runtime, 2**31)
    measure(client)
    assert client.post("/v1/machines", json=CREATE, headers=key("a")).status_code == 429
    using(runtime, 0)
    measure(client)
    assert client.post("/v1/machines", json=CREATE, headers=key("b")).status_code == 202


def test_a_stopped_machine_can_still_start_past_the_budget(served):
    client, runtime = served
    made = client.post("/v1/machines", json=CREATE, headers=key("a")).json()
    asyncio.run(asyncio.sleep(0.2))
    using(runtime, 2**31)
    measure(client)
    started = client.post(f"/v1/machines/{made['machineId']}/start", headers=key("b"))
    assert started.status_code == 202, started.text


@pytest.mark.parametrize("lost", [False, True], ids=["answered", "response_lost"])
def test_a_delete_at_the_budget_lets_the_next_create_through_at_once(served, lost):
    client, runtime = served
    made = client.post("/v1/machines", json=CREATE, headers=key("a")).json()
    id = made["machineId"]
    poll(client, made["id"], lambda op: op["state"] == "succeeded")
    measured = []

    async def measure_disks():
        measured.append(id)
        return {id: 2**30 + 1}

    runtime.measure_disks = measure_disks
    measure(client)
    assert client.post("/v1/machines", json=CREATE, headers=key("b")).status_code == 429

    remove_disk = runtime.remove_disk

    async def losing_the_response(machine_id):
        await remove_disk(machine_id)
        raise RuntimeUnavailable("the removal worked and its response was lost")

    if lost:
        runtime.remove_disk = losing_the_response
    confirmed = key("d") | {"X-Confirm-Delete": id}
    gone = client.delete(f"/v1/machines/{id}", headers=confirmed)
    assert gone.status_code == 202, gone.text
    poll(client, gone.json()["id"], succeeded_after_a_retry)

    again = client.post("/v1/machines", json=CREATE, headers=key("c"))
    assert again.status_code == 202, again.text
    assert client.get("/v1/pool").json()["disk"]["usedGiB"] == 0
    assert len(measured) == 1


@pytest.fixture
def limited(tmp_path):
    store = Store(tmp_path / "hostbox.sqlite3")
    caps = Capabilities(False, False, True, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=(FAKE_TEMPLATE,))
    host = host_from({"limits": {"disk_budget_gib": 6}})
    with TestClient(create_app(store, runtime, host, "hbo_t"), headers=TOKEN) as client:
        yield client
    store.close()


def sized(client, gib, name):
    body = CREATE | {"persistentDiskGiB": gib}
    return client.post("/v1/machines", json=body, headers=key(name))


def test_with_disk_limits_a_disk_past_what_the_pool_can_hold_is_refused(limited):
    first = sized(limited, 4, "a")
    assert first.status_code == 202, first.text
    refused = sized(limited, 3, "b")
    assert refused.status_code == 429, refused.text
    error = refused.json()["error"]
    assert (error["code"], error["retryable"]) == ("quota_exceeded", False)
    assert "4 GiB of 6 GiB" in error["message"]
    assert "delete" in error["message"]
    assert sized(limited, 2, "c").status_code == 202


def test_with_disk_limits_a_snapshot_holds_its_disk_size(limited):
    made = sized(limited, 3, "a").json()
    poll(limited, made["id"], lambda op: op["state"] == "succeeded")
    machine = made["machineId"]
    saved = limited.post(
        f"/v1/machines/{machine}/snapshots", json={"name": "s"}, headers=key("b")
    )
    assert saved.status_code == 202, saved.text
    poll(limited, saved.json()["id"], lambda op: op["state"] == "succeeded")
    again = limited.post(
        f"/v1/machines/{machine}/snapshots", json={"name": "t"}, headers=key("f")
    )
    assert again.status_code == 429, again.text
    assert sized(limited, 1, "c").status_code == 429
    gone = limited.delete(
        f"/v1/machines/{machine}", headers=key("d") | {"X-Confirm-Delete": machine}
    )
    poll(limited, gone.json()["id"], lambda op: op["state"] == "succeeded")
    assert sized(limited, 3, "e").status_code == 202


@pytest.mark.parametrize("how", ["copy", "folder", "both"])
def test_a_missing_snapshot_holds_the_budget_while_the_host_holds_its_bytes(
    limited, how
):
    made = sized(limited, 3, "a").json()
    poll(limited, made["id"], lambda op: op["state"] == "succeeded")
    machine = made["machineId"]
    saved = limited.post(
        f"/v1/machines/{machine}/snapshots", json={"name": "s"}, headers=key("b")
    )
    poll(limited, saved.json()["id"], lambda op: op["state"] == "succeeded")
    assert sized(limited, 3, "c").status_code == 429
    runtime, id = limited.app.state.runtime, saved.json()["snapshotId"]
    if how == "both":
        del runtime._host.snapshots[id]
    else:  # the copy's record is gone and its folder holds the bytes, or not
        runtime._host.hollow[id] = 7 if how == "copy" else 0
    measure(limited)
    assert limited.get(f"/v1/snapshots/{id}").json()["state"] == "missing"
    use = limited.app.state.reconciler.snapshot_use
    assert use.get(id) == (7 if how == "copy" else None if how == "both" else 0)
    assert sized(limited, 3, "d").status_code == (429 if how == "copy" else 202)


def test_the_pool_says_when_the_disk_was_measured_and_a_reap_measures_now(served):
    client, runtime = served
    client.app.state.reconciler.measured_at = None
    assert client.get("/v1/pool").json()["disk"]["measuredAt"] is None
    measure(client)
    using(runtime, 2**31)
    asked = datetime.now(UTC).replace(microsecond=0)
    assert client.post("/v1/admin/reap").status_code == 200
    disk = client.get("/v1/pool").json()["disk"]
    assert disk["usedGiB"] == 2.0
    assert datetime.fromisoformat(disk["measuredAt"]) >= asked


def test_the_measurement_began_before_the_snapshots_it_counts_were_listed(served):
    """usedGiB adds the snapshots the tick listed, so a snapshot sealed after that
    listing is not in it, and measuredAt must not be later than the listing."""
    client, runtime = served
    reconciler = client.app.state.reconciler
    ticks = iter(range(1, 1000))
    reconciler._now = lambda: (
        datetime(2026, 11, 6, tzinfo=UTC) + timedelta(seconds=next(ticks))
    )
    listed, list_snapshots = [], runtime.list_snapshots

    async def listing():
        listed.append(reconciler._now())
        return await list_snapshots()

    runtime.list_snapshots = listing
    assert client.post("/v1/admin/reap").status_code == 200
    assert reconciler.measured_at < listed[-1]
