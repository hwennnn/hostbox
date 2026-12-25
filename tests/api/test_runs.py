import asyncio
import json
import threading
from datetime import UTC, datetime
from time import monotonic, sleep

import pytest
from test_start_on_boot import hostboxd

from hostbox.api import runs as batches
from hostbox.api.errors import ApiError
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.fake import COUNTER, FakeRuntime


@pytest.fixture
def runtime(store):
    caps = Capabilities(True, False, False, False, 0)
    return FakeRuntime(caps, store.meta.install_id)


def runs(client, key="k", **body):
    return client.request("POST", "/v1/runs", body=body, key=key)


def until(client, id, ready, seconds=30):
    deadline = monotonic() + seconds
    while not ready(found := client.request("GET", f"/v1/runs/{id}")):
        assert monotonic() < deadline, found["counts"]
        sleep(0.05)
    return found


def ended(client, id):
    return until(client, id, lambda b: b["state"] == "ended")


def running(client, count=1):
    deadline = monotonic() + 30
    while len(found := client.machines("running")) < count:
        assert monotonic() < deadline, found
        sleep(0.05)
    return found


def test_twenty_runs_keep_their_results_in_order_and_leave_no_machine(store, runtime):
    with hostboxd(store, runtime) as client:
        inputs = [{"X": f"v{i}"} for i in range(19)] + [{}]
        sent = runs(client, argv=["printenv", "X"], inputs=inputs)
        assert runs(client, argv=["printenv", "X"], inputs=inputs) == sent
        done = ended(client, sent["id"])
        asked = {"output": 1}
        said = client.request("GET", f"/v1/runs/{sent['id']}", params=asked)["runs"]
        values = [f"v{i}\n" for i in range(19)] + [""]
        assert [r["stdout"] for r in said] == values
        assert [r["exitCode"] for r in done["runs"]] == [0] * 19 + [1]
        assert done["counts"] == dict.fromkeys(batches.COUNTED, 0) | {"exited": 20}
        assert (began := [r["startedAt"] for r in done["runs"]]) == sorted(began)
        assert client.machines() == []


def test_a_restart_fails_the_runs_it_cut_and_runs_the_rest(store, runtime):
    with hostboxd(store, runtime, slots=2) as client:
        sent = runs(client, cmd=COUNTER, timeoutSeconds=3, inputs=[{}] * 3)
        until(client, sent["id"], lambda b: b["counts"]["running"] == 2)
    with hostboxd(store, runtime, slots=2) as client:
        *cut, rest = ended(client, sent["id"])["runs"]
        said = [(r["state"], r["error"]["code"]) for r in cut]
        assert said == [("failed", "host_unavailable")] * 2
        assert (rest["state"], rest["exitCode"], rest["timedOut"]) == (
            "exited", 124, True
        )  # fmt: skip
        assert client.machines() == []


def test_a_token_that_cannot_create_is_refused(store, runtime):
    with hostboxd(store, runtime) as client:
        machine = client.settle(client.create({"name": "one"}), 60)
        body = {"name": "m", "scope": "machine", "machineId": machine["id"]}
        pinned = Client(client.url, client.create_token(body)["token"])
        with pytest.raises(HostboxError) as refused:
            runs(pinned, argv=["true"], inputs=[{}])
        assert refused.value.error["code"] == "permission_denied"


def test_a_batch_is_its_tokens_and_counts_against_its_machines(store, runtime):
    with hostboxd(store, runtime) as client:
        made = client.create_token({"name": "own", "maxMachines": 2})
        agent = Client(client.url, made["token"])
        other = Client(client.url, client.create_token({"name": "b"})["token"])
        held = agent.settle(agent.create({"name": "held"}), 60)
        sent = runs(agent, argv=["true"], inputs=[{}] * 4)
        done = ended(agent, sent["id"])
        assert done["tokenId"] == held["tokenId"]
        assert [r["state"] for r in done["runs"]] == ["exited"] * 4
        pairs = zip(done["runs"], done["runs"][1:], strict=False)
        assert all(a["endedAt"] <= b["startedAt"] for a, b in pairs)
        with pytest.raises(HostboxError) as hidden:
            other.request("GET", f"/v1/runs/{sent['id']}")
        assert hidden.value.error["code"] == "not_found"
        agent.settle(agent.create({"name": "full"}), 60)
        with pytest.raises(HostboxError) as refused:
            runs(agent, key="again", argv=["true"], inputs=[{}])
        assert refused.value.error["code"] == "quota_exceeded"
        assert len(client.machines()) == 2


def test_cancel_ends_queued_and_running_runs_and_leaves_no_machine(store, runtime):
    with hostboxd(store, runtime, slots=2) as client:
        sent = runs(client, cmd=COUNTER, timeoutSeconds=600, inputs=[{}] * 5)
        running(client, 2)
        path = f"/v1/runs/{sent['id']}"
        assert client.request("DELETE", path)["cancelledAt"]
        done = ended(client, sent["id"])
        assert [r["state"] for r in done["runs"]] == ["cancelled"] * 5
        assert client.request("DELETE", path)["cancelledAt"] == done["cancelledAt"]
        assert client.machines() == []


def test_cancel_ends_a_run_whose_create_waits_for_room(store, runtime):
    with hostboxd(store, runtime, slots=1) as client:
        held = client.settle(client.create({"name": "held"}), 60)
        sent = runs(client, argv=["true"], inputs=[{}])
        until(client, sent["id"], lambda b: b["runs"][0]["machineId"])
        client.request("DELETE", f"/v1/runs/{sent['id']}")
        done = until(client, sent["id"], lambda b: b["state"] == "ended", 10)
        assert [r["state"] for r in done["runs"]] == ["cancelled"]
        assert [m["id"] for m in client.machines()] == [held["id"]]


def test_a_batchs_calls_are_noted_under_its_token_as_direct_ones_are(store, runtime):
    with hostboxd(store, runtime) as client:
        made = client.create_token({"name": "own"})
        agent = Client(client.url, made["token"])
        sent = runs(agent, argv=["echo", "hi"], inputs=[{}])
        (run,) = ended(agent, sent["id"])["runs"]
        wide = {"mode": "allowlist", "hosts": ["example.com"]}
        sent = runs(agent, key="wide", argv=["true"], inputs=[{}], egress=wide)
        ended(agent, sent["id"])
        asked = {"token": made["id"]}
        trail = client.request("GET", "/v1/audit", params=asked)["entries"][::-1]
        keys = ("call", "machineId", "status", "code", "command")
        m = run["machineId"]
        assert [tuple(e[k] for k in keys) for e in trail] == [
            ("POST /v1/runs", None, 202, None, None),
            ("POST /v1/machines", m, 202, None, None),
            ("POST /v1/machines/{id}/exec", m, 200, None, "echo hi"),
            ("DELETE /v1/machines/{id}", m, 202, None, None),
            ("POST /v1/runs", None, 202, None, None),
            ("POST /v1/machines", None, 403, "permission_denied", None),
        ]


def test_a_batchs_first_call_is_noted_after_the_post_that_made_it(
    store, runtime, monkeypatch
):  # fmt: skip
    real = store.flush

    async def slow(upto=None):  # the POST's wait for the disk outlasts a refusal
        await asyncio.sleep(0.2)
        await real(upto)

    monkeypatch.setattr(store, "flush", slow)
    with hostboxd(store, runtime) as client:
        made = client.create_token({"name": "own"})
        agent = Client(client.url, made["token"])
        wide = {"mode": "allowlist", "hosts": ["example.com"]}
        ended(agent, runs(agent, argv=["true"], inputs=[{}], egress=wide)["id"])
        asked = {"token": made["id"]}
        trail = client.request("GET", "/v1/audit", params=asked)["entries"][::-1]
        assert [(e["call"], e["status"]) for e in trail] == [
            ("POST /v1/runs", 202),
            ("POST /v1/machines", 403),
        ]


def test_a_token_revoked_mid_batch_fails_its_queued_runs_and_leaves_no_machine(
    store, runtime
):  # fmt: skip
    with hostboxd(store, runtime, slots=1) as client:
        made = client.create_token({"name": "a", "scope": "all"})
        agent = Client(client.url, made["token"])
        sent = runs(agent, cmd=COUNTER, timeoutSeconds=600, inputs=[{}] * 3)
        running(client)
        client.request("DELETE", f"/v1/admin/tokens/{made['id']}")
        _, *queued = ended(client, sent["id"])["runs"]
        said = [(r["state"], r["error"]["code"]) for r in queued]
        assert said == [("failed", "permission_denied")] * 2
        assert client.machines() == []


def test_a_token_revoked_while_its_create_waits_for_room_ends_its_runs(
    store, runtime
):  # fmt: skip
    with hostboxd(store, runtime, slots=1) as client:
        held = client.settle(client.create({"name": "held"}), 60)
        made = client.create_token({"name": "a"})
        agent = Client(client.url, made["token"])
        sent = runs(agent, argv=["true"], inputs=[{}] * 2)
        until(client, sent["id"], lambda b: b["runs"][0]["machineId"])
        client.request("DELETE", f"/v1/admin/tokens/{made['id']}")
        done = until(client, sent["id"], lambda b: b["state"] == "ended", 10)
        said = [(r["state"], r["error"]["code"]) for r in done["runs"]]
        assert said == [("failed", "permission_denied")] * 2
        assert [m["id"] for m in client.machines()] == [held["id"]]


def test_a_token_revoked_as_its_create_is_sent_fails_the_run_as_denied(
    store, runtime, monkeypatch
):  # fmt: skip
    real, answered = batches.routes.create_machine, threading.Event()

    async def revoked_first(request):
        while not answered.is_set():  # the agent's own POST has had its answer
            await asyncio.sleep(0.01)
        maker = batches.CALLER.get().id
        await store.write(lambda tx: tx.revoke_token(maker, datetime.now(UTC)))
        return await real(request)

    monkeypatch.setattr(batches.routes, "create_machine", revoked_first)
    with hostboxd(store, runtime, slots=1) as client:
        agent = Client(client.url, client.create_token({"name": "a"})["token"])
        sent = runs(agent, argv=["true"], inputs=[{}] * 2)
        answered.set()
        done = until(client, sent["id"], lambda b: b["state"] == "ended", 10)
        said = [(r["state"], r["error"]["code"]) for r in done["runs"]]
        assert said == [("failed", "permission_denied")] * 2
        assert client.machines() == []


def test_a_cancel_during_the_delete_keeps_an_ended_commands_result(
    store, runtime, monkeypatch
):  # fmt: skip
    real, deleting = batches.DELETE, []

    async def paused(request, machine):
        deleting.append(machine)
        while len(deleting) < 2:
            await asyncio.sleep(0.01)
        return await real(request, machine)

    monkeypatch.setattr(batches, "DELETE", paused)
    with hostboxd(store, runtime) as client:
        sent = runs(client, argv=["echo", "hi"], inputs=[{}])
        until(client, sent["id"], lambda _: deleting)
        client.request("DELETE", f"/v1/runs/{sent['id']}")
        deleting.append("cancelled")
        (run,) = ended(client, sent["id"])["runs"]
        assert (run["state"], run["exitCode"], run["error"]) == ("exited", 0, None)
        path, asked = f"/v1/runs/{sent['id']}", {"output": 1}
        assert client.request("GET", path, params=asked)["runs"][0]["stdout"] == "hi\n"
        assert client.machines() == []


def test_cleanup_goes_by_the_runs_record_and_never_by_its_label(store, runtime):
    with hostboxd(store, runtime) as client:
        sent = runs(client, cmd=COUNTER, timeoutSeconds=2, inputs=[{}])
        (made,) = running(client)
        client.update(made["id"], {"metadata": {}})
        label = {"run": f"{sent['id']}/0"}
        body = {"name": "other", "desiredState": "stopped", "metadata": label}
        other = client.settle(client.create(body), 60)
        (run,) = ended(client, sent["id"])["runs"]
        assert (run["state"], run["machineId"]) == ("exited", made["id"])
        assert [m["id"] for m in client.machines()] == [other["id"]]


def test_a_runs_create_never_takes_a_key_a_client_sent(store, runtime):
    with hostboxd(store, runtime, slots=1) as client:
        sent = runs(client, cmd=COUNTER, timeoutSeconds=2, inputs=[{}] * 2)
        body = {"name": "mine", "desiredState": "stopped"}
        mine = client.request("POST", "/v1/machines", body=body, key=f"{sent['id']}/1")
        done = ended(client, sent["id"])["runs"]
        assert [r["state"] for r in done] == ["exited"] * 2
        assert mine["machineId"] not in [r["machineId"] for r in done]
        assert [m["id"] for m in client.machines()] == [mine["machineId"]]


def test_the_creates_own_commit_names_the_runs_machine(store, runtime, monkeypatch):
    real, seen = batches.routes.create_machine, []

    async def creating(request):
        made = json.loads((await real(request)).body)["machineId"]
        with store.read() as tx:
            row = tx._conn.execute("SELECT machine_id FROM runs").fetchone()[0]
        seen.append((row, made))
        raise RuntimeError("hostboxd stops between the create and the next write")

    monkeypatch.setattr(batches.routes, "create_machine", creating)
    with hostboxd(store, runtime) as client:
        (run,) = ended(client, runs(client, argv=["true"], inputs=[{}])["id"])["runs"]
        assert seen == [(run["machineId"], run["machineId"])]
        assert (run["state"], run["error"]["code"]) == ("failed", "internal")
        assert client.machines() == []


def test_a_batch_reads_light_and_its_output_by_pages(store, runtime):
    with hostboxd(store, runtime) as client:
        inputs = [{"X": f"v{i}"} for i in range(3)]
        sent = runs(client, argv=["printenv", "X"], inputs=inputs)
        light = ended(client, sent["id"])["runs"]
        assert [r["index"] for r in light] == [0, 1, 2]
        assert not any({"stdout", "stderr"} & r.keys() for r in light)
        path, asked = f"/v1/runs/{sent['id']}", {"output": 1, "after": 0, "limit": 1}
        (one,) = client.request("GET", path, params=asked)["runs"]
        assert (one["index"], one["stdout"], one["stderr"]) == (1, "v1\n", "")
        rest = client.request("GET", path, params={"output": 1, "after": 1})["runs"]
        assert [r["stdout"] for r in rest] == ["v2\n"]
        for past in ({"limit": 101}, {"after": 2**63}):
            with pytest.raises(HostboxError) as refused:
                client.request("GET", path, params={"output": 1, **past})
            assert refused.value.error["code"] == "bad_request"


def test_a_delete_that_fails_ends_its_run_in_time_and_no_other(
    store, runtime, monkeypatch
):  # fmt: skip
    real = batches.DELETE

    async def deleting(request, machine):
        index = request.headers["idempotency-key"].split("/")[1]
        if index == "0":
            raise RuntimeError("a bug in a delete")
        if index == "1":
            raise ApiError(batches.Http.OPERATION_CONFLICT, "busy")
        return await real(request, machine)

    monkeypatch.setattr(batches, "DELETE", deleting)
    monkeypatch.setattr(batches, "CLEAR_FOR", 1)
    with hostboxd(store, runtime) as client:
        sent = runs(client, argv=["true"], inputs=[{}] * 3)
        done = ended(client, sent["id"])["runs"]
        assert [r["state"] for r in done] == ["failed", "failed", "exited"]
        codes = [r["error"]["code"] for r in done[:2]]
        assert codes == ["internal", "operation_conflict"]
        assert all(r["machineId"] in r["error"]["message"] for r in done[:2])
        left = sorted(m["id"] for m in client.machines())
        assert left == sorted(r["machineId"] for r in done[:2])
