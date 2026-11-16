import asyncio
from functools import partial
from time import monotonic

import httpx
from test_exec_contract import listening, served

import hostbox.engine.reconciler as reconciler
from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base
from hostbox.runtime.fake import FakeRuntime

LISTING_SECONDS = 0.3


def slow_listing(runtime):
    """A real runtime takes a while to list after a boot: the first request comes
    before the reconciler's first look has finished."""
    listed = runtime.list_instances

    async def list_instances():
        await asyncio.sleep(LISTING_SECONDS)
        return await listed()

    runtime.list_instances = list_instances


def made(store):
    runtime = FakeRuntime(
        Capabilities(True, False, False, False, 0), store.meta.install_id
    )
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        client = Client(server.url, "hbo_t")
        machine = client.settle(client.create({"name": "t"}), 60)
    assert machine["state"] == "running"
    return runtime, machine


def answer(http, method, path, **body):
    key = {"Idempotency-Key": f"k{monotonic()}"}
    return http.request(method, path, json=body or None, timeout=30, headers=key)


def test_a_start_right_after_a_reboot_starts_the_machine(store):
    runtime, machine = made(store)
    runtime.lose_every_instance()
    slow_listing(runtime)
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        client = Client(server.url, "hbo_t")
        started = answer(client._http, "POST", f"/v1/machines/{machine['id']}/start")
        assert started.status_code == 202, started.text
        assert client.settle(started.json(), 60)["state"] == "running"
        ran = answer(
            client._http, "POST", f"/v1/machines/{machine['id']}/exec", cmd="echo hi"
        )
        assert (ran.status_code, ran.json()["stdout"]) == (200, "hi\n"), ran.text


def test_a_restart_keeps_a_running_machine_running(store):
    runtime, machine = made(store)
    slow_listing(runtime)
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        http = Client(server.url, "hbo_t")._http
        path = f"/v1/machines/{machine['id']}"
        ran = answer(http, "POST", f"{path}/exec", cmd="echo hi")
        assert (ran.status_code, ran.json()["stdout"]) == (200, "hi\n"), ran.text
        assert answer(http, "POST", f"{path}/start").status_code == 200
        assert answer(http, "POST", "/v1/admin/reap").status_code == 200
        now = answer(http, "GET", path).json()
        assert (now["state"], now["lastError"]) == ("running", None)
        assert now["runtime"]["instanceId"] == machine["runtime"]["instanceId"]
        kinds = [
            o["type"]
            for o in answer(http, "GET", "/v1/operations").json()["operations"]
        ]
        assert kinds == ["create"]


def test_until_the_runtime_answers_only_healthz_does(store, monkeypatch):
    monkeypatch.setattr(reconciler, "FIRST_LOOK_WAIT_SECONDS", 0.5)
    runtime, machine = made(store)
    runtime.faults.unavailable = "the engine is down"
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        http = Client(server.url, "hbo_t")._http
        health = httpx.get(f"{server.url}/healthz")
        assert (health.status_code, health.json()["status"]) == (200, "starting")
        began = monotonic()
        refused = answer(http, "GET", f"/v1/machines/{machine['id']}")
        assert refused.status_code == 503, refused.text
        error = refused.json()["error"]
        assert (error["code"], error["retryable"]) == ("host_unavailable", True)
        assert "the engine is down" in error["message"]
        assert monotonic() - began >= 0.5
        runtime.faults.unavailable = None
        assert answer(http, "GET", f"/v1/machines/{machine['id']}").status_code == 200
        assert httpx.get(f"{server.url}/healthz").json()["status"] == "ok"


def test_requests_wait_while_a_dead_guest_cannot_be_removed(store, monkeypatch):
    runtime, machine = made(store)
    runtime.die(next(iter(runtime._host.instances)))
    destroy, failures = runtime.destroy_instance, [1, 2]

    async def failing(instance_id):
        if failures:
            failures.pop()
            raise base.RuntimeUnavailable("the engine is busy")
        return await destroy(instance_id)

    monkeypatch.setattr(runtime, "destroy_instance", failing)
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        client = Client(server.url, "hbo_t")
        started = answer(client._http, "POST", f"/v1/machines/{machine['id']}/start")
        assert started.status_code == 202, started.text
        assert not failures
        assert client.settle(started.json(), 60)["state"] == "running"
