import asyncio

import pytest
from test_egress_counts import EGRESS, ask
from test_lifecycle_contract import code, finish, poll, serving, waiting

from hostbox.runtime import base
from hostbox.store.store import Store

DENIED = b"HTTP/1.1 403 Forbidden"
JOINED = b"HTTP/1.1 200 Connection established"
ENDED = ("succeeded", "failed")


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


def patched(client, path: str, hosts: list[str]) -> dict:
    egress = {"mode": "allowlist", "hosts": hosts}
    answer = client.patch(path, json={"egress": egress})
    assert answer.status_code == 200, answer.text
    assert answer.json()["egress"] == egress
    ended = poll(client, answer.json()["operationId"], lambda op: op["state"] in ENDED)
    assert (ended["type"], ended["state"]) == ("update_egress", "succeeded"), ended
    return ended["machine"]


def test_a_running_machines_new_hosts_apply_with_no_restart(store):
    with serving(store) as client:
        made = finish(client, client.post("/v1/machines", json={"egress": EGRESS}))
        id, path = made["id"], f"/v1/machines/{made['id']}"
        proxy = client.app.state.runtime.proxy
        assert client.portal.call(ask, proxy, id, "example.org") == DENIED
        calls = client.app.state.runtime.calls
        before = len(calls)
        patched(client, path, ["pypi.org", "example.org"])
        assert client.portal.call(ask, proxy, id, "example.org").endswith(JOINED)
        made_anew = {"ensure_instance", "destroy_instance", "suspend_instance"}
        assert "update_egress" in {name for name, _ in calls[before:]}
        assert not made_anew & {name for name, _ in calls[before:]}, calls[before:]
        machine = patched(client, path, ["example.org"])
        assert client.portal.call(ask, proxy, id, "pypi.org") == DENIED
        assert client.portal.call(ask, proxy, id, "example.org").endswith(JOINED)
        assert machine["runtime"]["instanceId"] == made["runtime"]["instanceId"]
        assert machine["runStartedAt"] == made["runStartedAt"]


def test_secrets_and_a_stopped_machine_wait_for_the_next_start(store):
    with serving(store) as client:
        made = finish(client, client.post("/v1/machines", json={"egress": EGRESS}))
        path = f"/v1/machines/{made['id']}"
        assert client.patch(path, json={"secrets": []}).json()["operationId"] is None
        finish(client, client.post(f"{path}/stop"))
        later = {"mode": "allowlist", "hosts": ["example.org"]}
        answer = client.patch(path, json={"egress": later})
        assert answer.json()["operationId"] is None, answer.text
        finish(client, client.post(f"{path}/start"))
        calls = client.app.state.runtime.calls
        started = [a["spec"].network for n, a in calls if n == "ensure_instance"]
        assert started[-1] == base.ProxyOnly(("example.org",))


def test_a_running_machine_keeps_its_mode_and_one_change_runs_at_a_time(store):
    with serving(store, slots=1) as client:
        made = finish(client, client.post("/v1/machines", json={"egress": EGRESS}))
        path = f"/v1/machines/{made['id']}"
        off = client.patch(path, json={"egress": {"mode": "none"}})
        assert code(off) == (409, "operation_conflict"), off.text
        assert "stop" in off.json()["error"]["message"]
        queued = waiting(client)
        hosts = {"mode": "allowlist", "hosts": ["example.org"]}
        busy = client.patch("/v1/machines/t", json={"egress": hosts})
        assert code(busy) == (409, "operation_conflict"), busy.text
        assert busy.json()["error"]["operationId"] == queued["id"]
        assert client.get(path).json()["egress"] == EGRESS


def held_update(client, path: str):
    runtime, release = client.app.state.runtime, asyncio.Event()
    sent = runtime.update_egress

    async def held(*args):
        await release.wait()
        await sent(*args)

    runtime.update_egress = held
    hosts = {"mode": "allowlist", "hosts": ["example.org"]}
    update = client.patch(path, json={"egress": hosts}).json()["operationId"]
    poll(client, update, lambda op: op["state"] == "running")
    return update, release


def stop_by(client, how: str, id: str, token: dict):
    if how == "stop":
        return client.post(f"/v1/machines/{id}/stop")
    if how == "revoke":
        body = {"stopMachines": True}
        return client.request("DELETE", f"/v1/admin/tokens/{token['id']}", json=body)
    return client.post("/v1/admin/drain", json={})


@pytest.mark.parametrize("how", ["stop", "revoke", "drain"])
def test_a_stop_replaces_an_egress_change_under_way(store, how):
    with serving(store) as client:
        token = client.post("/v1/admin/tokens", json={"name": "a", "scope": "own"})
        token = token.json()
        mine = {"Authorization": f"Bearer {token['token']}"}
        shut = {"egress": {"mode": "allowlist"}}
        made = client.post("/v1/machines", json=shut, headers=mine)
        made = finish(client, made)
        update, release = held_update(client, f"/v1/machines/{made['id']}")
        answer = stop_by(client, how, made["id"], token)
        assert answer.status_code in (200, 202), answer.text
        ended = poll(client, update, lambda op: op["state"] in ENDED)
        assert (ended["state"], ended["error"]["code"]) == ("failed", "superseded")
        client.portal.call(release.set)
        for _ in range(500):
            machine = client.get(f"/v1/machines/{made['id']}").json()
            if machine["state"] == "stopped":
                break
        assert (machine["state"], machine["desiredState"]) == ("stopped", "stopped")
