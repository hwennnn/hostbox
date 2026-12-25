import hashlib
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from time import sleep

import pytest
from api_page import PAGE, excluded_routes, tool_rows

from hostbox.api.auth import RULES
from hostbox.api.routes import ROUTES
from hostbox.client.client import Client
from hostbox.domain import types as t
from hostbox.mcp.tools import SCOPED

SERVED = [f"{method} {path}" for method, path, _ in ROUTES]
NO_TOOL = excluded_routes(PAGE) & set(SERVED)
NOW = datetime.now(UTC)
GONE, DENIED = (404, "not_found"), (403, "permission_denied")
PARKED = {"desiredState": "stopped"}
BY_MACHINE = (
    ("GET", "", None), ("PATCH", "", {}), ("DELETE", "", None), ("POST", "/stop", {}),
    ("POST", "/exec", {"cmd": "true"}), ("GET", "/files", None),
    ("GET", "/metrics", None), ("PUT", "/activity-leases/a", {}),
    ("POST", "/snapshots", {"name": "s"}), ("POST", "/desktop", {}),
    ("GET", "/desktop/screenshot", None),
)  # fmt: skip


def mint(rig, name, scope=t.TokenScope.OWN, machine=None, expires=None, limit=4):
    value = f"hba_{secrets.token_urlsafe(32)}"
    with rig.store.transaction() as tx:
        tx.insert_token(t.Token(
            id=f"tok_{name}", name=name, scope=scope, machine_id=machine,
            max_machines=limit, sha256=hashlib.sha256(value.encode()).hexdigest(),
            created=NOW, expires=expires, last_used=None, revoked=None,
        ))  # fmt: skip
    return Client(rig.server.url, value)


def said(answer):
    return answer.status_code, answer.json()["error"]["code"]


def ask(client, method, path, body=None, ref="k"):
    headers = {"Idempotency-Key": secrets.token_hex(4), "X-Confirm-Delete": ref}
    return client._http.request(method, path, json=body, headers=headers)


@pytest.mark.parametrize("route", SERVED)
def test_every_route_has_the_scope_rule_the_spec_gives_it(route):
    assert route in RULES, f"{route} has no scope rule"
    assert bool(RULES[route] - {t.TokenScope.OWNER}) == (route not in NO_TOOL)
    tools = tool_rows(PAGE)
    pinned = {r for name in SCOPED for r in tools[name].routes}
    wanted = route in pinned | {"GET /v1/operations/{id}", "GET /v1/snapshots/{id}"}
    assert (t.TokenScope.MACHINE in RULES[route]) == wanted


@pytest.mark.parametrize(("method", "tail", "body"), BY_MACHINE)
def test_an_own_token_cannot_tell_another_machine_exists(fake, method, tail, body):
    client = mint(fake, "a")
    for ref in (fake.machine["id"], fake.machine["name"]):
        answer = ask(client, method, f"/v1/machines/{ref}{tail}", body, ref)
        assert said(answer) == GONE, answer.text


def test_a_revoked_token_is_refused_on_the_very_next_request(fake):
    client = mint(fake, "a")
    assert client._http.get("/v1/host").status_code == 200
    with fake.store.transaction() as tx:
        tx.revoke_token("tok_a", NOW)
    late = mint(fake, "b", expires=NOW - timedelta(seconds=1))
    for ended in (client, late, Client(fake.server.url, f"hba_{'x' * 43}")):
        assert said(ended._http.get("/v1/host")) == (401, "invalid_key")


@pytest.mark.parametrize(
    "route", sorted(NO_TOOL - {"GET /healthz", "POST /v1/pair", "POST /v1/session"})
)
def test_a_route_with_no_tool_is_refused_even_at_scope_all(fake, route):
    client = mint(fake, "a", t.TokenScope.ALL)
    assert said(ask(client, *route.split())) == DENIED


def test_a_token_sees_only_what_it_made_and_is_named_on_it(fake):
    client = mint(fake, "a")
    mine = client.settle(client.create({"name": "mine", "desiredState": "stopped"}))
    assert mine["tokenId"] == "tok_a" and fake.machine["tokenId"] is None
    assert [m["id"] for m in client.machines()] == [mine["id"]]
    client.settle(client.save_snapshot("mine", "kept"))
    assert client.snapshot("kept")["tokenId"] == "tok_a"
    other = mint(fake, "b")
    assert other.snapshots() == []
    assert said(ask(other, "GET", "/v1/snapshots/kept")) == GONE
    assert said(ask(other, "POST", "/v1/machines", {"snapshotId": "kept"})) == GONE
    (op,) = Client(fake.server.url, "hbo_t").operations(fake.machine["id"])
    assert said(ask(client, "GET", f"/v1/operations/{op['id']}")) == GONE


def test_a_name_passed_to_another_token_is_out_of_reach(fake):
    client, other = mint(fake, "a"), mint(fake, "b")
    client.settle(client.create({"name": "x", "desiredState": "stopped"}))
    client.settle(client.delete("x", "x"))
    other.settle(other.create({"name": "x", "desiredState": "stopped"}))
    assert said(ask(client, "GET", "/v1/machines/x")) == GONE
    assert said(ask(client, "POST", "/v1/admin/reap")) == DENIED


def test_a_machine_token_works_on_its_machine_and_no_further(fake):
    id = fake.machine["id"]
    client = mint(fake, "a", t.TokenScope.MACHINE, id)
    assert client.exec(id, {"cmd": "true"})["exitCode"] == 0
    assert client.settle(client.act(id, "stop"), 30)["state"] == "stopped"
    assert said(ask(client, "DELETE", f"/v1/machines/{id}", ref=id)) == DENIED
    assert said(ask(client, "POST", "/v1/machines", {})) == DENIED
    for late in (60, 0, None):
        body = {"deleteAfterSeconds": late, "name": "x"}
        assert said(ask(client, "PATCH", f"/v1/machines/{id}", body)) == DENIED, late


def test_an_own_token_adds_no_egress_host_beyond_the_template(fake):
    client = mint(fake, "a")
    hosts = {"egress": {"mode": "allowlist", "hosts": ["example.com"]}}
    assert said(ask(client, "POST", "/v1/machines", hosts)) == DENIED
    none = {"egress": {"mode": "allowlist"}}
    made = ask(client, "POST", "/v1/machines", none)
    assert made.status_code == 202
    path = f"/v1/machines/{made.json()['machineId']}"
    assert said(ask(client, "PATCH", path, hosts)) == DENIED


def test_a_machine_token_cannot_change_egress_or_secrets(fake):
    id = fake.machine["id"]
    client = mint(fake, "a", t.TokenScope.MACHINE, id)
    before = client.machine(id)
    for wider in (
        {"egress": {"mode": "allowlist", "hosts": ["example.com"]}},
        {"egress": {"mode": "none"}},
        {"secrets": ["KEY"]},
        {"secrets": []},
        {"egress": None},
        {"secrets": None},
    ):
        answer = ask(client, "PATCH", f"/v1/machines/{id}", wider | {"name": "x"})
        assert said(answer) == DENIED, wider
    assert client.machine(id) == before


def test_a_key_belongs_to_the_token_that_sent_it(fake):
    sent = {"json": {}, "headers": {"Idempotency-Key": "same"}}
    a, b = (mint(fake, n)._http.post("/v1/machines", **sent) for n in "ab")
    assert a.json()["machineId"] != b.json()["machineId"]


@pytest.mark.parametrize("owner_first", [True, False])
def test_an_owner_key_cannot_reach_a_token_key(fake, owner_first):
    owner, agent = Client(fake.server.url, "hbo_t"), mint(fake, "a")
    sends = [
        (owner, "tok_a/shared"), (agent, "shared"),
    ][:: 1 if owner_first else -1]  # fmt: skip
    made = [
        who._http.post(
            "/v1/machines", json=PARKED, headers={"Idempotency-Key": key}
        ).json()["machineId"]
        for who, key in sends
    ]
    assert made[0] != made[1]
    mine = made[1] if owner_first else made[0]
    assert agent._http.get(f"/v1/machines/{mine}").status_code == 200


def test_an_own_token_stops_at_its_limit_however_fast_it_asks(fake):
    client = mint(fake, "a", limit=3)
    with ThreadPoolExecutor(8) as pool:
        answers = list(pool.map(
            lambda _: ask(client, "POST", "/v1/machines", PARKED), range(8)
        ))  # fmt: skip
    assert sorted(a.status_code for a in answers) == [202] * 3 + [429] * 5
    refused = next(a for a in answers if a.status_code == 429).json()["error"]
    assert (refused["code"], refused["retryable"]) == ("quota_exceeded", False)
    assert len(client.machines()) == 3


def test_a_replay_and_a_delete_are_not_held_to_the_limit(fake):
    client = mint(fake, "a", limit=1)
    sent = {"json": PARKED, "headers": {"Idempotency-Key": "first"}}
    first = client._http.post("/v1/machines", **sent)
    assert client._http.post("/v1/machines", **sent).json() == first.json()
    assert ask(client, "POST", "/v1/machines", PARKED).status_code == 429
    id = client.settle(first.json())["id"]
    client.settle(client.delete(id, id))
    assert ask(client, "POST", "/v1/machines", PARKED).status_code == 202
    wide = mint(fake, "b", t.TokenScope.ALL, limit=0)
    assert ask(wide, "POST", "/v1/machines", PARKED).status_code == 202


def test_an_own_token_follows_what_it_made_and_nothing_else(fake):
    client, other = mint(fake, "a"), mint(fake, "b")
    start = client.wait_events(None, None, 0)["last"]
    mine = client.settle(client.create(PARKED))["id"]
    theirs = other.settle(other.create(PARKED))["id"]
    with fake.store.transaction() as tx:
        tx.append_event(NOW, "gc", {"removed": 1})
    assert {o["machineId"] for o in client.operations()} == {mine}
    assert {o["machineId"] for o in client.operations(mine)} == {mine}
    sent = client.wait_events(start, None, 1)
    assert sent["events"] and {e["machineId"] for e in sent["events"]} == {mine}
    assert {e["machineId"] for e in client.wait_events(start, mine, 1)["events"]} == {
        mine
    }
    assert client.wait_events(sent["last"], None, 0)["events"] == []
    for path in ("/v1/operations", "/v1/events/stream"):
        answer = ask(client, "GET", f"{path}?machineId={theirs}")
        assert said(answer) == GONE, answer.text


def test_a_stream_picks_up_a_machine_made_after_it_opened(fake):
    client = mint(fake, "a")
    start = client.wait_events(None, None, 0)["last"]
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(client.wait_events, start, None, 5)
        sleep(0.2)
        mine = client.settle(client.create(PARKED))["id"]
        assert mine in {e["machineId"] for e in waiting.result()["events"]}


def test_a_stalled_body_cannot_reach_a_name_that_changed_hands(fake):
    client, other = mint(fake, "a"), mint(fake, "b")
    named = {"name": "x", "desiredState": "stopped"}
    client.settle(client.create(named))
    admitted, go = Event(), Event()

    def stalled():
        yield b'{"cmd":'
        admitted.set()
        go.wait(10)
        yield b' "true"}'

    with ThreadPoolExecutor(1) as pool:
        sent = pool.submit(
            client._http.post, "/v1/machines/x/exec", content=stalled(),
            headers={"Content-Type": "application/json"},
        )  # fmt: skip
        assert admitted.wait(10)
        client.settle(client.delete("x", "x"))
        other.settle(other.create(named))
        go.set()
        assert said(sent.result()) == GONE


def written(store) -> None:
    """Returns once every write asked for so far has ended: noting a token's use
    is one nothing waits for."""
    store._writer.submit(int).result()


def test_last_used_is_written_at_most_once_a_minute(fake):
    client = mint(fake, "a")
    value = client._http.headers["authorization"].removeprefix("Bearer ")
    digest = hashlib.sha256(value.encode()).hexdigest()

    def used():
        client._http.get("/v1/host")
        written(fake.store)
        with fake.store.transaction() as tx:
            return tx.token_by_hash(digest).last_used

    first = used()
    assert first is not None and used() == first
    with fake.store.transaction() as tx:
        tx.token_used("tok_a", first + timedelta(seconds=59))
        assert tx.token_by_hash(digest).last_used == first
        tx.token_used("tok_a", first + timedelta(seconds=60))
        assert tx.token_by_hash(digest).last_used > first


def test_an_all_token_must_have_an_expiry(fake):
    owner = Client(fake.server.url, "hbo_t")._http
    for scope in ("all", "own"):
        body = {"name": scope, "scope": scope, "expiresInDays": None}
        answer = owner.post("/v1/admin/tokens", json=body)
        assert answer.status_code == (400 if scope == "all" else 201), answer.text
    made = owner.post("/v1/admin/tokens", json={"name": "a", "scope": "all"}).json()
    assert made["expiresAt"] and made["token"].startswith("hba_")
