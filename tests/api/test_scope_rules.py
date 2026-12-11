from datetime import timedelta
from time import sleep

import pytest
from test_agent_tokens import DENIED, NOW, PARKED, SERVED, ask, mint, said
from test_token_ends import GONE as ENDED
from test_token_ends import revoke

from hostbox.api import auth, files
from hostbox.api import exec as exec_route
from hostbox.api.auth import RULES
from hostbox.domain import types as t

ONE = "/v1/machines/{id}"
SNAPSHOT = "/v1/snapshots/{id}"
TABLES = (
    "machines", "operations", "snapshots", "leases", "execs", "idempotency", "secrets",
)  # fmt: skip
OTHER_TOKENS = "SELECT * FROM tokens WHERE name != 'late'"
AN_AGENT_WRITES = [r for r in SERVED if not r.startswith("GET ") and RULES[r]]
RUN = {"cmd": "true"}
WRITES = {
    f"POST {ONE}/exec": ("/v1/machines/parked/exec", RUN),
    f"POST {ONE}/snapshots": (f"{ONE}/snapshots", {"name": "late"}),
    f"POST {ONE}/fork": (f"{ONE}/fork", {"name": "late"}),
    f"PUT {ONE}/files": (f"{ONE}/files?path=/data/late", {}),
    f"POST {ONE}/desktop/actions": (f"{ONE}/desktop/actions", {"type": "scroll",
                                                                "direction": "up"}),
    f"POST {ONE}/browser/actions": (f"{ONE}/browser/actions", {"type": "click",
                                                                "ref": "e1"}),
    "DELETE /v1/secrets/{name}": ("/v1/secrets/KEY", None),
    "PUT /v1/secrets/{name}": ("/v1/secrets/LATE", {"value": "v", "hosts": ["a.io"]}),
    "POST /v1/admin/tokens": ("/v1/admin/tokens", {"name": "made"}),
    "DELETE /v1/admin/tokens/{id}": ("/v1/admin/tokens/other", None),
}

MACHINES = ("t", "parked", "made")
OPERATIONS = ("owner ops", "pinned ops", "made ops")
SNAPSHOTS = ("owner snapshot", "made snapshot", "pinned snapshot")
EVENTS = (*MACHINES, "no machine")
EVERYTHING = {*MACHINES, *OPERATIONS, *SNAPSHOTS, *EVENTS}
THE_RULE = {
    "owner": EVERYTHING,
    "all": EVERYTHING,
    "own": {"made", "made ops", "made snapshot"},
    "machine": {"t", "pinned ops", "pinned snapshot"},
}
READS = {
    f"GET {ONE}": (ONE, MACHINES),
    f"GET {ONE}/metrics": (f"{ONE}/metrics", MACHINES),
    f"GET {ONE}/egress": (f"{ONE}/egress", MACHINES),
    f"GET {ONE}/files": (f"{ONE}/files?path=/data", MACHINES),
    f"GET {ONE}/files/content": (f"{ONE}/files/content?path=/data/seen", MACHINES),
    f"POST {ONE}/exec": (f"{ONE}/exec", MACHINES),
    f"GET {ONE}/desktop/screenshot": (f"{ONE}/desktop/screenshot", MACHINES),
    f"GET {ONE}/browser/snapshot": (f"{ONE}/browser/snapshot", MACHINES),
    "GET /v1/operations/{id}": ("/v1/operations/{id}", OPERATIONS),
    f"GET {SNAPSHOT}": (SNAPSHOT, SNAPSHOTS),
    "GET /v1/machines": ("/v1/machines", MACHINES),
    "GET /v1/operations": ("/v1/operations", OPERATIONS),
    "GET /v1/snapshots": ("/v1/snapshots", SNAPSHOTS),
    "GET /v1/events/stream": ("/v1/events/stream", EVENTS),
}
SHARED = {"GET /v1/host", "GET /v1/pool", "GET /v1/templates"}
ALL_ONLY = {"GET /v1/secrets", "GET /v1/audit"}
OWNER_ONLY = {
    "GET /metrics", "GET /healthz", "GET /v1/admin/tokens", "GET /",
    "GET /m/{id}", "GET /m/{id}/screen", "GET /web/{name}",
}  # fmt: skip
A_MACHINE_TOKEN_MAY = {
    f"GET {ONE}", f"GET {ONE}/metrics", f"GET {ONE}/files", f"POST {ONE}/exec",
    f"GET {ONE}/files/content", "GET /v1/operations/{id}", f"GET {SNAPSHOT}",
    f"GET {ONE}/egress",
}  # fmt: skip


def ends_once_admitted(rig, monkeypatch, name):
    real = auth.refuse_by_route

    def admitted(request, token):
        real(request, token)
        if token.name == name:
            revoke(rig, name)

    monkeypatch.setattr(auth, "refuse_by_route", admitted)


def written(rig):
    with rig.store.transaction() as tx:
        rows = {n: tx._conn.execute(f"SELECT * FROM {n}").fetchall() for n in TABLES}
        rows["tokens"] = tx._conn.execute(OTHER_TOKENS).fetchall()
    found = {name: [tuple(row) for row in kept] for name, kept in rows.items()}
    return found | {"draining": rig.server.app.state.converger.draining}


@pytest.fixture
def ready(fake):
    owner = fake.client
    owner.settle(owner.create({"name": "parked", "desiredState": "stopped"}))
    owner.settle(owner.save_snapshot("parked", "kept"))
    owner.hold_lease(fake.machine["id"], "held", 600)
    owner.put_secret("KEY", {"value": "v", "hosts": ["api.anthropic.com"]})
    mint(fake, "other")
    return fake


@pytest.mark.parametrize("route", AN_AGENT_WRITES)
def test_a_token_that_ends_once_admitted_writes_nothing(ready, monkeypatch, route):
    wide = t.TokenScope.ALL if t.TokenScope.ALL in RULES[route] else t.TokenScope.OWNER
    client = mint(ready, "late", wide, expires=NOW + timedelta(days=1))
    method, path = route.split()
    path, body = WRITES.get(route, (path, {}))
    ref = "kept" if path.startswith("/v1/snapshots") else ready.machine["id"]
    before = written(ready)
    ends_once_admitted(ready, monkeypatch, "late")
    answer = ask(client, method, path.format(id=ref, leaseId="held"), body, ref)
    assert said(answer) == ENDED, answer.text
    assert written(ready) == before


def test_a_token_revoked_between_body_chunks_creates_nothing(fake, monkeypatch):
    client = mint(fake, "a")
    ends_once_admitted(fake, monkeypatch, "a")

    def chunks():
        yield b'{"desiredState":'
        sleep(0.1)
        yield b'"stopped", "name": "late"}'

    headers = {"Content-Type": "application/json", "Idempotency-Key": "k"}
    answer = client._http.post("/v1/machines", content=chunks(), headers=headers)
    assert said(answer) == ENDED, answer.text
    with fake.store.transaction() as tx:
        assert tx.machine_by_ref("late") is None


def test_an_upload_is_not_committed_after_its_token_ends(fake, monkeypatch):
    path = f"/v1/machines/{fake.machine['id']}/files"

    async def body_ended(*_):
        revoke(fake)
        return 0

    monkeypatch.setattr(files, "upload", body_ended)
    client = mint(fake, "a", t.TokenScope.ALL)
    assert said(ask(client, "PUT", f"{path}?path=/data/late", {})) == ENDED
    assert fake.http.get(f"{path}/content?path=/data/late").status_code == 404


def test_no_command_starts_for_a_token_that_ended_during_its_checks(fake, monkeypatch):
    client = mint(fake, "a", t.TokenScope.ALL)
    before = written(fake)["execs"]

    async def checked(*_):
        revoke(fake)

    monkeypatch.setattr(exec_route, "refuse_bad_cwd", checked)
    path = f"/v1/machines/{fake.machine['id']}/exec"
    assert said(ask(client, "POST", path, RUN | {"cwd": "/"})) == ENDED
    assert written(fake)["execs"] == before


def test_an_ended_token_gets_no_replay_of_what_it_did(fake, monkeypatch):
    client = mint(fake, "a")
    sent = {"json": PARKED, "headers": {"Idempotency-Key": "k"}}
    assert client._http.post("/v1/machines", **sent).status_code == 202
    ends_once_admitted(fake, monkeypatch, "a")
    assert said(client._http.post("/v1/machines", **sent)) == ENDED


@pytest.fixture
def world(fake):
    """Machine t is the owner's, and a machine token works on it. Made is an own
    token's. Each has operations, and each caller's rows can be told apart."""
    owner, id = fake.client, fake.machine["id"]
    pinned = mint(fake, "pinned", t.TokenScope.MACHINE, id)
    maker = mint(fake, "maker")
    parked = owner.settle(owner.create({"name": "parked", "desiredState": "stopped"}))
    made = maker.settle(maker.create({"name": "made", "desiredState": "stopped"}))
    owner.settle(owner.save_snapshot("parked", "kept"))
    maker.settle(maker.save_snapshot("made", "mine"))
    maker.settle(maker.act("made", "start"))
    asked = set()
    for step in ("stop", "pinned", "start"):
        saving = step == "pinned"
        operation = pinned.save_snapshot(id, step) if saving else pinned.act(id, step)
        asked.add(operation["id"])
        pinned.settle(operation)
    owner.write_file(id, "/data/seen", b"x")
    maker.write_file("made", "/data/seen", b"x")
    with fake.store.transaction() as tx:
        tx.append_event(NOW, "probe", {})
    ops = {o["id"] for m in (id, parked["id"]) for o in owner.operations(m)}
    rows = {
        "t": {id}, "parked": {parked["id"]}, "made": {made["id"]},
        "owner ops": ops - asked, "pinned ops": asked,
        "made ops": {o["id"] for o in owner.operations(made["id"])},
        "owner snapshot": {owner.snapshot("kept")["id"]},
        "made snapshot": {owner.snapshot("mine")["id"]},
        "pinned snapshot": {owner.snapshot("pinned")["id"]},
        "no machine": {None},
    }  # fmt: skip
    wide = mint(fake, "wide", t.TokenScope.ALL)
    return rows, {"owner": owner, "all": wide, "own": maker, "machine": pinned}


def seen(client, method, path, every):
    if path == "/v1/events/stream":
        sent = client.wait_events(0, None, 1)["events"]
        return {event["machineId"] for event in sent}
    if "{id}" not in path:
        listed = ask(client, method, path).json()[path.rsplit("/")[-1]]
        return {row["id"] for row in listed}
    answers = {
        id: ask(client, method, path.format(id=id), RUN if method == "POST" else None)
        for id in every
    }
    assert {a.status_code for a in answers.values()} <= {200, 404, 409}
    return {id for id, answer in answers.items() if answer.status_code != 404}


def test_every_read_route_is_held_to_the_rule_here():
    reads = {r for r in SERVED if r.startswith("GET ")}
    assert reads == {*READS, *SHARED, *OWNER_ONLY, *ALL_ONLY} - {f"POST {ONE}/exec"}


@pytest.mark.parametrize("caller", THE_RULE)
@pytest.mark.parametrize("route", READS)
def test_each_read_route_shows_what_the_rule_names(world, route, caller):
    rows, callers = world
    client, (method, _), (path, groups) = callers[caller], route.split(), READS[route]
    if caller == "machine" and route not in A_MACHINE_TOKEN_MAY:
        assert said(ask(client, method, path.format(id="x"))) == DENIED
        return
    every = {id for group in groups for id in rows[group]}
    wanted = {
        id for group in groups if group in THE_RULE[caller] for id in rows[group]
    }  # fmt: skip
    assert seen(client, method, path, every) == wanted


@pytest.mark.parametrize("caller", THE_RULE)
@pytest.mark.parametrize("route", sorted(SHARED | {"GET /metrics"}))
def test_host_stats_go_to_the_scopes_the_routes_name(world, route, caller):
    answer = ask(world[1][caller], *route.split())
    if caller == "owner" or (route in SHARED and caller != "machine"):
        assert answer.status_code == 200, answer.text
    else:
        assert said(answer) == DENIED
