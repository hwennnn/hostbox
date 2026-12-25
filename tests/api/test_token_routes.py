import asyncio
import threading
from datetime import timedelta
from types import SimpleNamespace

from test_agent_tokens import NOW, mint, said, written

from hostbox.api.auth import owner_token
from hostbox.api.pair import Pairing
from hostbox.client.client import Client

TOKENS = "/v1/admin/tokens"
OBJECT = (
    "id", "name", "scope", "machineId", "maxMachines", "machines", "createdAt",
    "expiresAt", "lastUsedAt", "revokedAt", "madeBy",
)  # fmt: skip


def owner(fake):
    return Client(fake.server.url, "hbo_t")._http


def test_a_made_token_works_and_its_value_is_never_read_back(fake):
    http = owner(fake)
    machine = fake.machine["name"]
    pinned = {"name": "a", "scope": "machine", "machineId": machine}
    made = http.post(TOKENS, json=pinned)
    assert made.status_code == 201, made.text
    body = made.json()
    assert body["machineId"] == fake.machine["id"] and body["expiresAt"]
    agent = Client(fake.server.url, body.pop("token"))
    assert agent.machine(machine)["id"] == fake.machine["id"]
    written(fake.store)
    (row,) = http.get(TOKENS).json()["tokens"]
    assert set(row) == set(OBJECT)
    assert row["lastUsedAt"] and row | {"lastUsedAt": None} == body
    assert "token" not in http.delete(f"{TOKENS}/a").json()
    assert said(agent._http.get("/v1/host")) == (401, "invalid_key")


def test_a_name_in_use_and_a_missing_machine_are_refused(fake):
    http = owner(fake)
    assert http.post(TOKENS, json={"name": "a"}).status_code == 201
    assert said(http.post(TOKENS, json={"name": "a"})) == (409, "name_taken")
    lost = {"name": "b", "scope": "machine", "machineId": "nope"}
    assert said(http.post(TOKENS, json=lost)) == (404, "not_found")
    empty = lost | {"machineId": ""}
    assert said(http.post(TOKENS, json=empty)) == (400, "bad_request")
    assert said(http.post(TOKENS, json={"name": "b", "scope": "machine"})) == (
        400, "bad_request",
    )  # fmt: skip
    http.delete(f"{TOKENS}/a")
    assert http.post(TOKENS, json={"name": "a"}).status_code == 201


def test_a_number_past_what_the_store_holds_is_refused(fake):
    http = owner(fake)
    huge = {"name": "huge", "maxMachines": 2**63}
    assert said(http.post(TOKENS, json=huge)) == (400, "bad_request")
    most = http.post(TOKENS, json=huge | {"maxMachines": 2**63 - 1})
    assert most.status_code == 201 and most.json()["maxMachines"] == 2**63 - 1


def test_a_second_revoke_answers_the_same_and_stop_stops(fake):
    agent = mint(fake, "a")
    agent.settle(agent.create({"name": "mine"}))
    http = owner(fake)
    first = http.request("DELETE", f"{TOKENS}/tok_a", json={"stopMachines": True})
    assert first.status_code == 200 and first.json()["machines"] == 1
    assert http.delete(f"{TOKENS}/a").json() == first.json()
    stopping = Client(fake.server.url, "hbo_t").machine("mine")
    assert stopping["desiredState"] == "stopped"
    assert said(http.delete(f"{TOKENS}/nope")) == (404, "not_found")


def test_stop_on_revoke_reaches_a_machine_that_is_still_starting(fake):
    agent, held, entered = mint(fake, "a"), threading.Event(), threading.Event()
    launch = fake.runtime.ensure_instance

    async def slow(spec):
        entered.set()
        await asyncio.to_thread(held.wait, 10)
        return await launch(spec)

    fake.runtime.ensure_instance = slow
    made, http = agent.create({"name": "mine"}), owner(fake)
    assert entered.wait(5)
    http.request("DELETE", f"{TOKENS}/a", json={"stopMachines": True})
    me = Client(fake.server.url, "hbo_t")
    assert me.machine("mine")["desiredState"] == "stopped"
    held.set()
    assert me.settle(made)["state"] == "running"
    (stop,) = http.post("/v1/admin/reap").json()["reaper"]["actions"]
    assert stop["type"] == "stop" and stop["trigger"] == "api"
    stopping = me.request("GET", f"/v1/operations/{stop['operationId']}")
    assert me.settle(stopping)["state"] == "stopped"


def test_a_token_revoked_over_7_days_ago_is_not_listed(fake):
    mint(fake, "old")
    mint(fake, "new")
    with fake.store.transaction() as tx:
        tx.revoke_token("tok_old", NOW - timedelta(days=7, seconds=1))
        tx.revoke_token("tok_new", NOW - timedelta(days=6))
    names = [row["name"] for row in owner(fake).get(TOKENS).json()["tokens"]]
    assert names == ["new"]


def test_the_owner_token_follows_its_file_and_only_a_whole_token(tmp_path):
    path, first, second = tmp_path / "token", f"hbo_{'a' * 43}", f"hbo_{'b' * 43}"
    pairing = Pairing()
    state = SimpleNamespace(
        token=first, token_file=path, token_seen=None, pairing=pairing, links={1: 2}
    )
    pairing.make(NOW)
    for text in ("", "hbo_", f"{second}\n", first):
        path.write_text(text)
        assert owner_token(state) == first
    assert pairing.live
    for text in (second, first):
        path.with_name("new").write_text(text)
        path.with_name("new").replace(path)
        assert owner_token(state) == text
    assert pairing.live is None and state.links == {}
    path.unlink()
    assert owner_token(state) == first
