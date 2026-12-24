import asyncio
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.api.oauth import OAUTH
from hostbox.api.routes import ROUTES
from hostbox.api.runs import RUNS
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.engine.reaper import Reaper
from hostbox.runtime import base
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store, Transaction

CONFLICT = "operation_conflict"
CONFIRMED = {"X-Confirm-Delete": "t"}
API_MD = Path(__file__).parents[2] / "docs/spec/api.md"
AUTH = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
TEMPLATES = (
    Template(id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256),
    Template(id="base", version="2", digest="sha256:c", desktop=False, min_mem_mib=256),
    Template(id="big", version="1", digest="sha256:d", desktop=True, min_mem_mib=1024),
)


def with_key(request):
    if request.method != "GET":
        request.headers.setdefault("Idempotency-Key", uuid4().hex)


@contextmanager
def serving(store, runtime=None, suspend=True, slots=4, mem=2048, **settings):
    caps = Capabilities(suspend, False, False, False, 0)
    runtime = runtime or FakeRuntime(caps, store.meta.install_id, templates=TEMPLATES)
    budget = Budget(max_instances=slots, mem_budget_mib=mem, vcpu_budget=4)
    host = Host(budget=budget, **settings)
    app = create_app(store, runtime, host, "hbo_t")
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as client:
        client.event_hooks["request"] = [with_key]
        yield client


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def client(store):
    with serving(store) as client:
        yield client


def poll(client, id, reached):
    for _ in range(500):
        operation = client.get(f"/v1/operations/{id}").json()
        if reached(operation):
            return operation
    pytest.fail(f"operation did not get there: {operation}")


def finish(client, response):
    assert response.status_code == 202, response.text
    id = response.json()["id"]
    return poll(client, id, lambda op: op["state"] == "succeeded")["machine"]


def create(client):
    return finish(client, client.post("/v1/machines", json={"name": "t"}))


def act(client, action, **options):
    return finish(client, client.post(f"/v1/machines/t/{action}", **options))


def waiting(client):
    id = client.post("/v1/machines", json={"name": "t"}).json()["id"]
    return poll(client, id, lambda op: op["phase"] == "waiting_for_slot")


def code(response):
    return response.status_code, response.json()["error"]["code"]


def test_create_start_stop_delete(client):
    machine = finish(client, client.post("/v1/machines", json={"name": "t"}))
    assert (machine["state"], machine["slotHeld"]) == ("running", True)
    assert finish(client, client.post("/v1/machines/t/stop"))["state"] == "stopped"
    started = finish(client, client.post(f"/v1/machines/{machine['id']}/start"))
    assert started["runtime"]["ready"] is True
    gone = client.delete("/v1/machines/t", headers=CONFIRMED)
    assert finish(client, gone)["state"] == "deleted"


def test_unknown_field_is_refused(client):
    response = client.post("/v1/machines", json={"name": "t", "nam": "u"})
    assert code(response) == (400, "unknown_field")
    assert "'nam'" in response.text and "'name'" in response.text
    assert code(client.get("/v1/machines/t")) == (404, "not_found")


def test_delete_needs_confirmation(client):
    machine = finish(client, client.post("/v1/machines", json={"name": "t"}))
    for headers in ({}, {"X-Confirm-Delete": "other"}):
        response = client.delete("/v1/machines/t", headers=headers)
        assert code(response) == (409, "delete_confirmation_required")
    assert client.get("/v1/machines/t").json()["state"] == "running"
    confirmed = {"X-Confirm-Delete": machine["id"]}
    assert client.delete("/v1/machines/t", headers=confirmed).status_code == 202


def test_loopback_without_token_is_401(client):
    client.headers.pop("Authorization")
    response = client.get("/v1/machines/t")
    assert code(response) == (401, "missing_key")
    assert response.headers["X-Request-Id"].startswith("req_")
    wrong = client.get("/v1/machines/t", headers={"Authorization": b"Bearer \xe9"})
    assert code(wrong) == (401, "invalid_key")
    rebound = client.get("/v1/machines/t", headers={"Host": "evil.example:8817"})
    assert code(rebound) == (403, "permission_denied")


def test_same_key_replays(client):
    key = {"Idempotency-Key": "k"}
    first = client.post("/v1/machines", json={"name": "t"}, headers=key)
    again = client.post("/v1/machines", json={"name": "t"}, headers=key)
    assert (again.status_code, again.content) == (202, first.content)
    other_body = client.post("/v1/machines", json={"name": "u"}, headers=key)
    assert code(other_body) == (409, "idempotency_conflict")
    other_path = client.post("/v1/machines/t/stop", headers=key)
    assert code(other_path) == (409, "idempotency_conflict")


def test_a_noop_replays_and_a_refusal_does_not(client):
    noop, refused = {"Idempotency-Key": "noop"}, {"Idempotency-Key": "refused"}
    create(client)
    first = client.post("/v1/machines/t/start", headers=noop)
    act(client, "stop")
    again = client.post("/v1/machines/t/start", headers=noop)
    assert (again.status_code, again.content) == (200, first.content)
    resume = client.post("/v1/machines/t/resume", headers=refused)
    assert code(resume) == (409, "machine_not_running")
    act(client, "start")
    assert client.post("/v1/machines/t/resume", headers=refused).status_code == 200


def test_key_must_be_one_to_128_printable_characters(client):
    client.event_hooks["request"] = []
    for headers in ({}, *({"Idempotency-Key": k} for k in ("k" * 129, b"\xe9"))):
        response = client.post("/v1/machines", headers=headers)
        assert code(response) == (400, "bad_request")
        assert "Idempotency-Key" in response.text
    fine = client.post("/v1/machines", headers={"Idempotency-Key": "k" * 128})
    assert fine.status_code == 202


@contextmanager
def closing_client(store, monkeypatch):
    """Only lifespan shutdown may call keep_noted while the gate below is armed."""
    with monkeypatch.context() as patch:
        patch.setattr(Reaper, "run", lambda self: asyncio.Event().wait())
        with serving(store, slots=1) as client:
            yield client, patch


@contextmanager
def last_write(client, patch, operation):
    """Submit after the audit flush and let the real writer deliver its callback
    on the last loop turn, after cancellation of the task waiting for it."""
    driver, store = client.app.state.converger, client.app.state.store
    ready, flushed, submitted = threading.Event(), asyncio.Event(), asyncio.Event()
    release, flush = threading.Event(), store.keep_noted
    method = "admit" if operation == "grant" else "_commit"
    original = getattr(driver, method)

    async def late(*args):
        # admit takes no arguments. For _commit, delay only the terminal step.
        op = args[1].operation if args else None
        if op is None or (op.type == operation and op.state == "succeeded"):
            ready.set()
            await flushed.wait()
            submitted.set()
        await original(*args)

    async def shutdown():
        result = await flush()
        held = store._writer.submit(release.wait, 5)
        flushed.set()
        await asyncio.wait_for(submitted.wait(), 5)
        loop = asyncio.get_running_loop()
        close = loop.shutdown_default_executor

        async def last_turn(*args, **kwargs):
            await close(*args, **kwargs)
            release.set()
            assert held.result(5)
            # Let the real writer enqueue the callback before this turn ends.
            store._writer.submit(lambda: None).result(5)

        patch.setattr(loop, "shutdown_default_executor", last_turn)
        return result

    patch.setattr(driver, method, late)
    yield
    assert ready.wait(5)
    patch.setattr(store, "keep_noted", shutdown)


def test_shutdown_does_not_start_admission_after_the_last_commit(store, monkeypatch):
    with closing_client(store, monkeypatch) as (client, patch):
        driver = client.app.state.converger
        with last_write(client, patch, "create"):
            response = client.post("/v1/machines", json={"name": "t"})
            assert response.status_code == 202

    with store.read() as tx:
        assert tx.machine_by_ref("t").state == "running"
    # The commit callback ran, including the metric before the admission kick.
    assert driver.metrics.registry.get_sample_value(
        "hostbox_create_to_ready_seconds_count", {"template": "base"}
    ) == 1
    assert not driver._admitting


@pytest.mark.parametrize("late", ["stop", "grant"])
def test_a_waiter_recovers_on_the_same_app_after_a_late_write(store, monkeypatch, late):
    with closing_client(store, monkeypatch) as (client, patch):
        app = client.app
        create(client)
        waiter = client.post("/v1/machines", json={"name": "second"}).json()["id"]
        poll(client, waiter, lambda op: op["phase"] == "waiting_for_slot")
        client.portal.call(app.state.converger.settle)
        with last_write(client, patch, late):
            assert client.post("/v1/machines/t/stop").status_code == 202

    with store.read() as tx:
        assert tx.machine_by_ref("t").state == "stopped"
        assert len(tx.slots()) == (1 if late == "grant" else 0)
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as restarted:
        done = poll(restarted, waiter, lambda op: op["state"] == "succeeded")
        assert done["machine"]["state"] == "running"
        # Recovery must also reopen admission for subsequent releases.
        restarted.event_hooks["request"] = [with_key]
        third = restarted.post("/v1/machines", json={"name": "third"}).json()["id"]
        poll(restarted, third, lambda op: op["phase"] == "waiting_for_slot")
        restarted.portal.call(app.state.converger.settle)
        assert restarted.post("/v1/machines/second/stop").status_code == 202
        last = poll(restarted, third, lambda op: op["state"] == "succeeded")
        restarted.portal.call(app.state.converger.settle)
    with store.read() as tx:
        assert [slot.machine_id for slot in tx.slots()] == [last["machine"]["id"]]
        events = tx.events_after(0, 100)
        grants = [e.operation_id for e in events if e.kind == "slot_granted"]
        assert grants.count(waiter) == grants.count(third) == 1


@pytest.mark.parametrize("late", ["snapshot", "create"])
def test_a_fork_finishes_across_shutdown(store, monkeypatch, late):
    with closing_client(store, monkeypatch) as (client, patch):
        app = client.app
        body = {"name": "t", "desiredState": "stopped"}
        finish(client, client.post("/v1/machines", json=body))
        client.portal.call(app.state.converger.settle)
        with last_write(client, patch, late):
            fork = client.post("/v1/machines/t/fork", json={"name": "kid", "count": 1})
            child = fork.json()["operations"][0]["id"]

    with store.read() as tx:
        (snapshot,) = tx.snapshots()
        assert snapshot.state == ("ready" if late == "snapshot" else "deleting")
    assert not app.state.reconciler._sweeps
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as restarted:
        done = poll(restarted, child, lambda op: op["state"] == "succeeded")
        assert done["machine"]["state"] == "stopped"
        restarted.portal.call(app.state.converger.settle)
        restarted.portal.call(app.state.reconciler.tick)
    with store.read() as tx:
        assert not tx.snapshots()


def test_suspend_is_409_without_capability(store):
    with serving(store, suspend=False) as client:
        create(client)
        response = client.post("/v1/machines/t/suspend")
        assert code(response) == (409, "unsupported_on_runtime")
        assert response.json()["error"]["capability"] == "suspend"
        assert response.json()["error"]["retryable"] is False
        assert client.get("/v1/machines/t").json()["state"] == "running"


def test_each_state_answers_as_the_table_says(client):
    def answers(machine, **expected):
        for action, answer in expected.items():
            response = client.post(f"/v1/machines/t/{action}")
            if answer == 200:
                assert (response.status_code, response.json()) == (200, machine)
            else:
                assert code(response) == (409, answer)
                assert response.json()["error"]["retryable"] is False

    answers(create(client), start=200, resume=200)
    answers(act(client, "suspend"), suspend=200, stop=CONFLICT, start=CONFLICT)
    act(client, "resume")
    stopped = act(client, "stop")
    answers(stopped, stop=200, resume="machine_not_running", suspend=CONFLICT)
    assert "start it" in client.post("/v1/machines/t/resume").text


def test_an_active_operation_refuses_all_but_delete(store):
    with serving(store, slots=0) as client:
        replaced = waiting(client)
        stop = client.post("/v1/machines/t/stop")
        assert code(stop) == (409, CONFLICT)
        error = stop.json()["error"]
        assert (error["retryable"], error["operationId"]) == (True, replaced["id"])
        gone = client.delete("/v1/machines/t", headers=CONFIRMED)
        assert finish(client, gone)["state"] == "deleted"
        ended = client.get(f"/v1/operations/{replaced['id']}").json()
    assert (ended["state"], ended["error"]["code"]) == ("failed", "superseded")


def test_delete_while_deleting_answers_the_active_delete(client):
    create(client)
    client.app.state.runtime.faults.unavailable = "down"
    first = client.delete("/v1/machines/t", headers=CONFIRMED)
    second = client.delete("/v1/machines/t", headers=CONFIRMED)
    assert (second.status_code, second.json()["id"]) == (202, first.json()["id"])


def test_deleted_is_404_after_replay_of_the_key(client):
    create(client)
    keyed = CONFIRMED | {"Idempotency-Key": "k"}
    first = client.delete("/v1/machines/t", headers=keyed)
    finish(client, first)
    replayed = client.delete("/v1/machines/t", headers=keyed)
    assert (replayed.status_code, replayed.content) == (202, first.content)
    fresh = client.delete("/v1/machines/t", headers=CONFIRMED)
    assert code(fresh) == (404, "not_found")


def test_stop_gives_process_one_its_timeout(client):
    create(client)
    act(client, "stop", json={"timeoutSeconds": 7})
    act(client, "start")
    act(client, "stop")
    calls = client.app.state.runtime.calls
    grace = [a["grace_seconds"] for name, a in calls if name == "destroy_instance"]
    assert grace == [7, 10]
    late = client.post("/v1/machines/t/stop", json={"timeoutSeconds": 601})
    assert code(late) == (400, "bad_request")


def test_processes_are_preserved_only_by_a_resume(client):
    actions = ("suspend", "resume", "stop", "start")
    machines = [create(client), *(act(client, a) for a in actions)]
    preserved = [m["runtime"]["processesPreserved"] for m in machines]
    assert preserved == [False, False, True, False, False]


def test_startup_recovers_an_operation_in_flight(store):
    with serving(store, slots=0) as client:
        id, runtime = waiting(client)["id"], client.app.state.runtime
    with serving(store, runtime) as client:
        ended = poll(client, id, lambda op: op["state"] == "succeeded")
    assert ended["machine"]["state"] == "running"


def test_failed_operation_carries_its_error(client):
    machine = create(client)
    act(client, "suspend")
    client.portal.call(client.app.state.runtime.remove_image, machine["id"])
    id = client.post("/v1/machines/t/resume").json()["id"]
    failed = poll(client, id, lambda op: op["state"] == "failed")
    assert failed["error"] == {
        "code": "resume_failed", "message": "resume_failed",
        "retryable": False, "retryAfterSeconds": None,
    }  # fmt: skip
    assert client.get("/v1/machines/t").json()["state"] == "stopped"


def test_a_bug_is_500_internal_and_keeps_nothing(client, monkeypatch, caplog):
    with monkeypatch.context() as patch:
        patch.setattr(Transaction, "remember", lambda *_: 1 / 0)
        response = client.post("/v1/machines", json={"name": "t"})
    assert code(response) == (500, "internal")
    assert "division" not in response.text
    assert response.json()["error"]["requestId"] in caplog.text
    assert code(client.get("/v1/machines/t")) == (404, "not_found")


def test_env_reaches_the_instance_after_a_restart(store):
    env = {"GREETING": "hello", "EMPTY": ""}
    with serving(store) as client:
        made = client.post("/v1/machines", json={
            "name": "t", "desiredState": "stopped", "env": env,
        })  # fmt: skip
        assert finish(client, made)["state"] == "stopped"
        runtime = client.app.state.runtime
    with serving(store, runtime) as client:
        assert act(client, "start")["env"] == env
    (spec,) = [a["spec"] for name, a in runtime.calls if name == "ensure_instance"]
    assert spec.env == env


def test_missing_template_is_404_and_nothing_is_fetched(client):
    said = {
        "nope": "hostbox template build nope --dockerfile PATH",
        "base@9": "hostbox template install base",
    }
    for ref, command in said.items():
        response = client.post("/v1/machines", json={"templateId": ref})
        assert code(response) == (404, "not_found")
        assert command in response.text
    called = {name for name, _ in client.app.state.runtime.calls}
    assert "list_templates" in called
    reads = ("list_", "measure_")
    assert {name for name in called if not name.startswith(reads)} == set()
    with client.app.state.store.transaction() as tx:
        assert tx.machines() == []


def test_template_is_the_newest_unless_a_version_is_named(client):
    def template_of(body):
        machine = finish(client, client.post("/v1/machines", json=body))
        return machine["template"], machine["spec"]["memMiB"]

    newest = {"id": "base", "version": "2", "digest": "sha256:c", "newerVersion": None}
    assert template_of({}) == (newest, 512)
    older = {"id": "base", "version": "1", "digest": "sha256:b", "newerVersion": "2"}
    assert template_of({"templateId": "base@1"}) == (older, 512)
    big = {"id": "big", "version": "1", "digest": "sha256:d", "newerVersion": None}
    assert template_of({"templateId": "big"}) == (big, 1024)


def documented(marker):
    section = API_MD.read_text().split(f"{marker}\n")[1]
    return json.loads(re.search(r"```json\n(.*?)```", section, re.S).group(1))


def shape(value):
    if not isinstance(value, dict):
        return None
    free = ("metadata", "env")
    return {k: None if k in free else shape(v) for k, v in value.items()}


def test_machine_object_is_the_documented_one(client):
    machine = create(client)
    assert shape(machine) == shape(documented("### Machine"))
    assert client.get("/v1/machines/t").json() == machine
    assert machine["capabilities"]["suspend"] is True
    assert machine["storage"]["limitEnforced"] is False


def test_create_keeps_every_setting(client):
    body = {
        "vcpus": 2, "memMiB": 1024, "persistentDiskGiB": 7, "priority": "interactive",
        "idleAction": "none", "idleAfterSeconds": 60, "maxRunMinutes": -1,
        "deleteAfterSeconds": 60, "metadata": {"ticket": "142"},
        "egress": {"mode": "none"}, "secrets": [], "failFast": False,
    }  # fmt: skip
    machine = finish(client, client.post("/v1/machines", json=body))
    calls = client.app.state.runtime.calls
    assert [a["size_gib"] for n, a in calls if n == "ensure_disk"] == [7]
    assert machine["spec"] == {"vcpus": 2, "memMiB": 1024, "persistentDiskGiB": 7}
    assert machine["deleteAt"] > machine["createdAt"]
    assert re.fullmatch("m-[0-9a-f]{8}", machine["name"])
    kept = ("priority", "idleAction", "idleAfterSeconds", "maxRunMinutes", "metadata")
    assert {k: machine[k] for k in kept} == {k: body[k] for k in kept}


@pytest.mark.parametrize("field, size", [
    ("vcpus", 3), ("memMiB", 2049), ("persistentDiskGiB", 21),
])  # fmt: skip
def test_size_above_a_limit_is_refused(client, field, size):
    response = client.post("/v1/machines", json={field: size})
    assert code(response) == (400, "spec_not_allowed")
    assert field in response.text


def test_size_that_can_never_fit_the_budget_is_refused(store):
    with serving(store, max_machine_mem_mib=4096) as client:
        response = client.post("/v1/machines", json={"memMiB": 4096})
        assert code(response) == (400, "spec_not_allowed")


@pytest.mark.parametrize("field, value", [
    ("name", "Bad_Name"), ("vcpus", 0), ("vcpus", "1"), ("memMiB", 255),
    ("persistentDiskGiB", 101), ("priority", "soon"), ("idleAction", "nap"),
    ("idleAfterSeconds", 59), ("maxRunMinutes", 0), ("maxRunMinutes", -2),
    ("deleteAfterSeconds", 59), ("env", {"1BAD": "x"}), ("env", {"HOME": "/x"}),
    ("env", {"HOSTBOX_X": "x"}), ("env", {"OPENAI_API_KEY": "x"}), ("env", {"A": 1}),
    ("env", {"HTTPS_PROXY": "http://wrong.invalid:9"}),
    ("env", {f"N{i}": "x" for i in range(65)}), ("metadata", {"a b": "x"}),
    ("metadata", {"k": "x" * 513}), ("metadata", {f"k{i}": "x" for i in range(33)}),
    ("egress", {"mode": "all"}), ("egress", {"hosts": ["h"] * 65}),
])  # fmt: skip
def test_a_bad_value_is_refused_by_name(client, field, value):
    response = client.post("/v1/machines", json={field: value})
    assert code(response) == (400, "bad_request")
    assert field in response.text


def test_egress_on_create_sets_the_machines_allowlist(client):
    egress = {"mode": "allowlist", "hosts": ["pypi.org", "registry.npmjs.org"]}
    machine = finish(client, client.post("/v1/machines", json={"egress": egress}))
    assert machine["egress"] == egress
    calls = client.app.state.runtime.calls
    started = [a["spec"].network for n, a in calls if n == "ensure_instance"]
    assert started[-1] == base.ProxyOnly(("pypi.org", "registry.npmjs.org"))


@pytest.mark.parametrize("host", ["*.pypi.org", "PyPI.org", "pypi.org:443", "-a.b"])
def test_an_egress_host_is_an_exact_hostname(client, host):
    egress = {"mode": "allowlist", "hosts": [host]}
    response = client.post("/v1/machines", json={"egress": egress})
    assert code(response) == (400, "bad_request")


def test_idle_suspend_needs_the_capability(store):
    with serving(store, suspend=False) as client:
        response = client.post("/v1/machines", json={"idleAction": "suspend"})
        assert code(response) == (409, "unsupported_on_runtime")


def test_replay_survives_a_restart(store):
    key = {"Idempotency-Key": "k"}
    with serving(store) as client:
        first = client.post("/v1/machines", json={"name": "t"}, headers=key)
        finish(client, first)
        runtime = client.app.state.runtime
    with serving(store, runtime) as client:
        again = client.post("/v1/machines", json={"name": "t"}, headers=key)
        assert (again.status_code, again.content) == (202, first.content)
        other = client.post("/v1/machines", json={"name": "u"}, headers=key)
        assert code(other) == (409, "idempotency_conflict")
    with store.transaction() as tx:
        assert len(tx.machines()) == 1


def test_two_concurrent_requests_with_one_key(client):
    async def both_in_flight():
        barrier = asyncio.Barrier(2)

        async def body():
            await barrier.wait()
            yield b'{"name": "t"}'

        transport = httpx.ASGITransport(client.app)
        base = "http://127.0.0.1:8817"
        headers = AUTH | {"Content-Type": "application/json", "Idempotency-Key": "k"}
        async with httpx.AsyncClient(transport=transport, base_url=base) as caller:
            return await asyncio.gather(*(
                caller.post("/v1/machines", headers=headers, content=body())
                for _ in range(2)
            ))  # fmt: skip

    first, second = client.portal.call(both_in_flight)
    assert (first.status_code, second.status_code) == (202, 202)
    assert first.content == second.content
    finish(client, first)
    with client.app.state.store.transaction() as tx:
        assert len(tx.machines()) == 1
        assert len(tx.active_operations()) == 0
    runtime = client.app.state.runtime
    assert [name for name, _ in runtime.calls].count("ensure_disk") == 1


def test_name_taken_says_so(client):
    create(client)
    response = client.post("/v1/machines", json={"name": "t"})
    assert code(response) == (409, "name_taken")
    assert response.json()["error"]["message"] != "name_taken"


def test_a_conflict_found_by_the_store_says_so(client):
    create(client)
    act(client, "stop")
    store = client.app.state.store
    with store.transaction() as tx:
        machine = tx.machine_by_ref("t")
        ended = tx.last_run(machine.id)
        active = replace(ended, id="op_stray", state="queued")
        tx.insert_operation(active)
    response = client.post("/v1/machines/t/start")
    assert code(response) == (409, CONFLICT)
    error = response.json()["error"]
    assert error["message"] != CONFLICT
    assert (error["retryable"], error["operationId"]) == (True, "op_stray")


def make(client, name, **fields):
    body = {"name": name, "desiredState": "stopped", **fields}
    return finish(client, client.post("/v1/machines", json=body))


def names(response):
    return [machine["name"] for machine in response.json()["machines"]]


def test_route_table_is_what_the_app_serves(client):
    routes = client.app.routes
    served = {(m, r.path) for r in routes for m in getattr(r, "methods", ())}
    assert served == {(method, path) for method, path, _ in (*ROUTES, *RUNS, *OAUTH)}
    signing_in = {f"{method} {path}" for method, path, _ in OAUTH}
    assert {f"{method} {path}" for method, path in served} - signing_in == {
        "GET /healthz", "POST /v1/admin/pair", "POST /v1/pair",
        "POST /v1/session", "GET /", "GET /m/{id}", "GET /m/{id}/screen",
        "GET /web/{name}",
        "GET /v1/host", "GET /v1/templates",
        "GET /v1/operations", "POST /v1/runs", "GET /v1/runs/{id}",
        "DELETE /v1/runs/{id}", "GET /v1/runs/{id}/events",
        "GET /v1/operations/{id}", "POST /v1/machines", "GET /v1/machines",
        "GET /v1/machines/{id}", "PATCH /v1/machines/{id}",
        "DELETE /v1/machines/{id}", "POST /v1/machines/{id}/start",
        "POST /v1/machines/{id}/stop", "POST /v1/machines/{id}/suspend",
        "POST /v1/machines/{id}/resume", "POST /v1/admin/reap", "POST /v1/admin/drain",
        "POST /v1/machines/{id}/fork",
        "GET /v1/pool", "GET /v1/events/stream", "GET /metrics",
        "POST /v1/admin/gc",
        "PUT /v1/machines/{id}/activity-leases/{leaseId}",
        "DELETE /v1/machines/{id}/activity-leases/{leaseId}",
        "POST /v1/machines/{id}/exec", "GET /v1/machines/{id}/files",
        "GET /v1/machines/{id}/files/content", "PUT /v1/machines/{id}/files",
        "POST /v1/machines/{id}/snapshots", "GET /v1/snapshots",
        "GET /v1/snapshots/{id}", "DELETE /v1/snapshots/{id}",
        "GET /v1/machines/{id}/metrics", "POST /v1/admin/tokens",
        "GET /v1/machines/{id}/egress",
        "GET /v1/admin/tokens", "DELETE /v1/admin/tokens/{id}",
        "PUT /v1/secrets/{name}", "GET /v1/secrets", "DELETE /v1/secrets/{name}",
        "GET /v1/audit",
        "POST /v1/machines/{id}/access", "POST /v1/machines/{id}/desktop",
        "GET /v1/machines/{id}/desktop/screenshot",
        "POST /v1/machines/{id}/desktop/actions",
        "POST /v1/machines/{id}/desktop/view",
        "GET /v1/machines/{id}/browser/snapshot",
        "POST /v1/machines/{id}/browser/actions",
    }  # fmt: skip
    for method, path, _ in ROUTES:
        ends_at_once = {"Last-Event-ID": "not a seq"}
        response = client.request(
            method, path.replace("{id}", "t"), headers=ends_at_once
        )
        assert "no route" not in response.text


def test_only_healthz_and_pair_go_without_a_token(client):
    client.headers.pop("Authorization")
    for method, path, _ in ROUTES:
        response = client.request(method, path)
        if path == "/healthz":
            assert response.json() == {
                "service": "hostboxd", "status": "ok", "version": "0.1.0",
            }  # fmt: skip
        elif path in ("/v1/pair", "/v1/session"):
            assert code(response) == (400, "bad_request")
        elif path in ("/", "/m/{id}", "/m/{id}/screen"):
            assert "hostbox pair" in response.text
        else:
            assert code(response) == (401, "missing_key")
    rebound = client.get("/healthz", headers={"Host": "evil.example:8817"})
    assert code(rebound) == (403, "permission_denied")


def test_unknown_route_answers_the_error_body(client):
    for method, path in (
        ("GET", "/v1/nope"), ("DELETE", "/v1/templates"), ("GET", "/v1/machines/"),
    ):  # fmt: skip
        response = client.request(method, path)
        assert code(response) == (404, "not_found")
        assert path in response.text
        error = response.json()["error"]
        assert error["requestId"] == response.headers["X-Request-Id"]


def test_allowed_hosts_extend_the_host_check(store):
    with serving(store, allowed_hosts=("box.tail.ts.net",)) as client:
        allowed = client.get("/healthz", headers={"Host": "box.tail.ts.net"})
        assert allowed.status_code == 200
        other = client.get("/healthz", headers={"Host": "other.tail.ts.net"})
        assert code(other) == (403, "permission_denied")


def test_host_is_the_documented_one(client):
    host = client.get("/v1/host").json()
    assert shape(host) == shape(documented("`GET /v1/host`:"))
    assert host["runtime"]["kind"] == "fake"
    assert host["capabilities"]["suspend"] is True
    assert host["pool"] == {
        "maxInstances": 4, "memBudgetMiB": 2048, "vcpuBudget": 4, "maxQueue": 1000,
    }  # fmt: skip
    assert host["limits"] == {
        "maxMachineMemMiB": 2048, "maxMachineVcpus": 2, "diskBudgetGiB": 20,
    }  # fmt: skip
    assert host["draining"] is False


def test_templates_are_listed(client):
    listed = client.get("/v1/templates").json()["templates"]
    assert listed[2] == {
        "id": "big", "version": "1", "digest": "sha256:d", "desktop": True,
        "minMemMiB": 1024, "vcpus": 1, "egressHosts": [], "built": True,
        "bytes": None, "machines": 0, "snapshots": 0, "beforeInstall": False,
    }  # fmt: skip
    assert len(listed) == 3


def test_wait_holds_while_nothing_changes(store):
    with serving(store, slots=0) as client:
        id, began = waiting(client)["id"], monotonic()
        held = client.get(f"/v1/operations/{id}?wait=1s").json()
        assert monotonic() - began >= 1
        assert (held["state"], held["phase"]) == ("queued", "waiting_for_slot")
        client.delete("/v1/machines/t", headers=CONFIRMED)


def test_wait_answers_when_the_operation_changes(store):
    with serving(store, slots=0) as client, ThreadPoolExecutor(1) as pool:
        id, began = waiting(client)["id"], monotonic()
        waiter = pool.submit(client.get, f"/v1/operations/{id}?wait=30s")
        client.delete("/v1/machines/t", headers=CONFIRMED)
        assert waiter.result().json()["error"]["code"] == "superseded"
        # The operation ends superseded either way: only answering well inside
        # the 30 s hold tells the change from the hold running out.
        assert monotonic() - began < 15


def test_wait_answers_a_change_that_is_not_the_end(store):
    with serving(store, slots=1) as client, ThreadPoolExecutor(1) as pool:
        create(client)
        client.app.state.runtime.faults.fail_next.add("ensure_instance")
        id = client.post("/v1/machines", json={"name": "u"}).json()["id"]
        poll(client, id, lambda op: op["phase"] == "waiting_for_slot")
        waiter = pool.submit(client.get, f"/v1/operations/{id}?wait=30s")
        sleep(0.2)
        client.post("/v1/machines/t/stop")
        changed = waiter.result().json()
    assert (changed["state"], changed["phase"]) == ("running", "launching")


def test_wait_does_not_hold_an_ended_operation(client):
    id = client.post("/v1/machines", json={"name": "t"}).json()["id"]
    poll(client, id, lambda op: op["state"] == "succeeded")
    began = monotonic()
    assert client.get(f"/v1/operations/{id}?wait=30s").status_code == 200
    assert monotonic() - began < 15, "it held an ended operation for its wait"


def test_wait_is_at_most_thirty_seconds(client):
    id = client.post("/v1/machines", json={"name": "t"}).json()["id"]
    for wait in ("31s", "1m", "soon", "-1s"):
        response = client.get(f"/v1/operations/{id}?wait={wait}")
        assert code(response) == (400, "bad_request")
        assert "wait: write it like 25s, at most 30s" in response.text
    assert code(client.get("/v1/operations/op_x?wait=1s")) == (404, "not_found")


def test_list_machines_filters_and_pages(client):
    make(client, "a", metadata={"district": "x", "ticket": "1"})
    make(client, "b", metadata={"district": "x"})
    make(client, "c", metadata={"district": "y:z"})
    make(client, "t")
    finish(client, client.delete("/v1/machines/t", headers=CONFIRMED))
    assert names(client.get("/v1/machines")) == ["c", "b", "a"]
    assert names(client.get("/v1/machines?metadata=district:x")) == ["b", "a"]
    both = "/v1/machines?metadata=district:x&metadata=ticket:1"
    assert names(client.get(both)) == ["a"]
    assert names(client.get("/v1/machines?metadata=district:y:z")) == ["c"]
    assert names(client.get("/v1/machines?state=running")) == []
    assert names(client.get("/v1/machines?state=deleted")) == ["t"]
    first = client.get("/v1/machines?limit=2").json()
    assert [m["name"] for m in first["machines"]] == ["c", "b"]
    rest = client.get(f"/v1/machines?limit=2&cursor={first['nextCursor']}").json()
    assert [m["name"] for m in rest["machines"]] == ["a"]
    assert rest["nextCursor"] is None


def test_list_machines_refuses_a_bad_filter(client):
    for query in ("limit=0", "limit=201", "limit=x", "state=nope", "metadata=nocolon"):
        response = client.get(f"/v1/machines?{query}")
        assert code(response) == (400, "bad_request")
        assert query.partition("=")[0] in response.text


def test_list_operations_filters_and_pages(client):
    machine = make(client, "a")
    make(client, "b")
    started = client.post("/v1/machines/a/start")
    finish(client, started)

    def listed(query):
        return client.get(f"/v1/operations?{query}").json()

    def types(query):
        return [op["type"] for op in listed(query)["operations"]]

    assert types("") == ["start", "create", "create"]
    assert types("machineId=a") == types(f"machineId={machine['id']}")
    assert types("machineId=a") == ["start", "create"]
    assert types("state=failed") == []
    first = listed("limit=1")
    assert first["operations"][0]["id"] == started.json()["id"]
    assert types(f"limit=2&cursor={first['nextCursor']}") == ["create", "create"]
    assert listed(f"cursor={first['nextCursor']}")["nextCursor"] is None
    assert code(client.get("/v1/operations?machineId=nope")) == (404, "not_found")
    assert code(client.get("/v1/operations?state=nope")) == (400, "bad_request")


def test_patch_changes_settings_and_keeps_the_rest(client):
    before = make(client, "t", metadata={"old": "1"}, env={"A": "1"})
    changes = {
        "name": "u", "priority": "interactive", "idleAction": "none",
        "idleAfterSeconds": 60, "maxRunMinutes": -1, "metadata": {"new": "2"},
    }  # fmt: skip
    response = client.patch("/v1/machines/t", json=changes | {"deleteAfterSeconds": 60})
    assert response.status_code == 200
    machine = response.json()
    assert {k: machine[k] for k in changes} == changes
    assert machine["revision"] == before["revision"] + 1
    assert machine["deleteAt"] is not None
    assert (machine["env"], machine["id"]) == (before["env"], before["id"])
    assert client.get("/v1/machines/u").json() == machine
    cleared = client.patch("/v1/machines/u", json={"deleteAfterSeconds": 0}).json()
    assert cleared["deleteAt"] is None


def test_patch_refuses_what_it_does_not_take(client):
    make(client, "t")
    make(client, "other")
    for field, value, expected in (
        ("vcpus", 2, "unknown_field"), ("templateId", "base", "unknown_field"),
        ("env", {}, "unknown_field"), ("deleteAfterSeconds", 59, "bad_request"),
        ("secrets", ["S"], "bad_request"), ("name", "other", "name_taken"),
    ):  # fmt: skip
        response = client.patch("/v1/machines/t", json={field: value})
        assert code(response)[1] == expected
    assert code(client.patch("/v1/machines/nope")) == (404, "not_found")


def test_patch_replays_its_key(client):
    make(client, "t")
    key = {"Idempotency-Key": "k"}
    first = client.patch("/v1/machines/t", json={"name": "u"}, headers=key)
    client.patch("/v1/machines/u", json={"name": "v"})
    again = client.patch("/v1/machines/t", json={"name": "u"}, headers=key)
    assert (again.status_code, again.content) == (200, first.content)
    assert client.get("/v1/machines/v").status_code == 200


def test_patch_to_idle_suspend_needs_the_capability(store):
    with serving(store, suspend=False) as client:
        make(client, "t")
        response = client.patch("/v1/machines/t", json={"idleAction": "suspend"})
        assert code(response) == (409, "unsupported_on_runtime")
        assert response.json()["error"]["capability"] == "suspend"


def test_patch_during_an_operation_does_not_stop_it(store):
    with serving(store, slots=0) as client:
        waiting(client)
        patched = client.patch("/v1/machines/t", json={"metadata": {"k": "v"}})
        assert patched.status_code == 200
        gone = client.delete("/v1/machines/t", headers=CONFIRMED)
        machine = finish(client, gone)
    assert (machine["state"], machine["metadata"]) == ("deleted", {"k": "v"})


def test_patch_on_a_deleted_machine_is_refused(client):
    create(client)
    finish(client, client.delete("/v1/machines/t", headers=CONFIRMED))
    response = client.patch("/v1/machines/t", json={"priority": "interactive"})
    assert code(response) == (409, CONFLICT)
    assert response.json()["error"]["retryable"] is False


def test_lists_are_newest_first_when_ids_sort_the_other_way(client, monkeypatch):
    ids = iter("zyxwvutsrq")
    monkeypatch.setattr("hostbox.api.routes.ulid", lambda: next(ids))
    first = make(client, "a")
    second = make(client, "b")
    page = client.get("/v1/operations?limit=1").json()
    assert page["operations"][0]["machineId"] == second["id"]
    rest = client.get(f"/v1/operations?limit=1&cursor={page['nextCursor']}").json()
    assert rest["operations"][0]["machineId"] == first["id"]
    machines = client.get("/v1/machines?limit=1").json()
    assert machines["machines"][0]["name"] == "b"
    rest = client.get(f"/v1/machines?limit=1&cursor={machines['nextCursor']}").json()
    assert rest["machines"][0]["name"] == "a"


def test_a_template_built_after_hostboxd_started_can_be_used(store):
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    with serving(store, runtime) as client:
        assert client.get("/v1/templates").json() == {"templates": []}
        assert client.post("/v1/machines", json={"name": "t"}).status_code == 404
        runtime.templates.extend(TEMPLATES)
        assert [x["id"] for x in client.get("/v1/templates").json()["templates"]] == [
            x.id for x in TEMPLATES
        ]
        assert client.post("/v1/machines", json={"name": "t"}).status_code == 202


def test_templates_stay_listed_while_the_runtime_cannot_answer(store):
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=TEMPLATES)
    with serving(store, runtime) as client:
        runtime.faults.unavailable = "engine down"
        assert len(client.get("/v1/templates").json()["templates"]) == len(TEMPLATES)
