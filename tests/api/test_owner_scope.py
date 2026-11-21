from datetime import UTC, datetime, timedelta
from time import sleep

import httpx
import pytest
from test_agent_tokens import SERVED, ask, mint, said
from test_token_routes import TOKENS, owner

from hostbox.api.auth import RULES
from hostbox.client.client import Client
from hostbox.domain.types import TokenScope as Scope
from hostbox.mcp.tools import for_scope

PUBLIC = {"GET /healthz", "POST /v1/pair", "POST /v1/session", "GET /"}
# Scope owner reaches what scope all reaches, and these. Each line says what a
# call leaves behind once the credential has ended.
BEYOND_ALL = {
    "POST /v1/admin/tokens": "a token of scope own, machine, or all: listed, revocable",
    "GET /v1/admin/tokens": "nothing",
    "DELETE /v1/admin/tokens/{id}": "nothing: it only ends a token",
    "PUT /v1/secrets/{name}": "a secret, sent only to the hosts it names",
}
# Past a few failed checks, the limiter answers for the token check.
ENDED = {(401, "invalid_key"), (429, "quota_exceeded")}
OWNER_ONLY = sorted({r for r in SERVED if not RULES[r]} - PUBLIC)


def reach(scope):
    return {r for r in SERVED if scope in RULES[r]}


def test_scope_owner_reaches_a_named_set_and_no_route_that_makes_a_session():
    assert for_scope("owner", None) == {} and for_scope("own", None)
    assert reach(Scope.OWNER) == reach(Scope.ALL) | set(BEYOND_ALL)
    assert {"POST /v1/admin/pair", "POST /v1/machines/{id}/access"} <= set(OWNER_ONLY)
    assert all(not RULES[r] for r in PUBLIC)


def test_only_the_bearer_owner_token_makes_a_token_of_scope_owner(fake):
    asked = {"name": "o", "scope": "owner", "expiresInDays": 1}
    made = owner(fake).post(TOKENS, json=asked)
    assert made.status_code == 201, made.text
    held = Client(fake.server.url, made.json()["token"])
    machine = fake.machine["id"]
    for path in ("/v1/admin/pair", f"/v1/machines/{machine}/access"):
        assert said(ask(held, "POST", path, {"port": 80})) == (403, "permission_denied")
    again = asked | {"name": "o2"}
    assert said(held._http.post(TOKENS, json=again)) == (403, "permission_denied")
    with httpx.Client(base_url=fake.server.url) as page:
        assert page.post("/v1/session", json={"token": "hbo_t"}).status_code == 204
        origin = {"Origin": fake.server.url.rstrip("/")}
        by_cookie = page.post(TOKENS, json=again, headers=origin)
        assert said(by_cookie) == (403, "permission_denied")
        wide = {"name": "w", "scope": "all", "expiresInDays": 1}
        assert page.post(TOKENS, json=wide, headers=origin).status_code == 201


@pytest.mark.parametrize("end", ["revoked", "expired"])
def test_nothing_it_made_acts_as_the_owner_once_it_has_ended(fake, end):
    expires = datetime.now(UTC) + timedelta(seconds=1 if end == "expired" else 9)
    held = mint(fake, "o", Scope.OWNER, expires=expires)
    machine = fake.machine["id"]
    made = {}
    for scope in ("own", "all", "machine"):
        body = {"name": scope, "scope": scope, "expiresInDays": 30}
        body |= {"machineId": machine} if scope == "machine" else {}
        made[scope] = Client(fake.server.url, held.create_token(body)["token"])
    held.put_secret("KEY", {"value": "v", "hosts": ["example.com"]})
    held.settle(held.create({"name": "by-it", "desiredState": "stopped"}))
    if end == "revoked":
        assert owner(fake).delete(f"{TOKENS}/o").status_code == 200
    else:
        sleep(max(0, (expires - datetime.now(UTC)).total_seconds()) + 0.1)
    for route in sorted(reach(Scope.OWNER)):
        path = route.split()[1].replace("{id}", machine)
        answer = ask(held, route.split()[0], path, {})
        assert said(answer) in ENDED, route
    listed = {x["name"]: x for x in owner(fake).get(TOKENS).json()["tokens"]}
    assert {"own", "all", "machine"} <= set(listed)
    for scope, client in made.items():
        for route in OWNER_ONLY + sorted(BEYOND_ALL):
            path = route.split()[1].replace("{id}", machine)
            answer = ask(client, route.split()[0], path, {"scope": "owner"})
            assert said(answer) == (403, "permission_denied"), (scope, route)
        assert owner(fake).delete(f"{TOKENS}/{scope}").status_code == 200
        assert said(client._http.get("/v1/host")) in ENDED


def test_an_owner_credential_ends_itself_and_the_other_scopes_and_no_other_one(fake):
    later = datetime.now(UTC) + timedelta(days=1)
    first = mint(fake, "owner-aaaaaaaaaa", Scope.OWNER, expires=later)
    second = mint(fake, "owner-bbbbbbbbbb", Scope.OWNER, expires=later)
    mint(fake, "wide", Scope.ALL, expires=later)
    answer = first._http.delete(f"{TOKENS}/owner-bbbbbbbbbb")
    assert said(answer) == (403, "permission_denied")
    assert second._http.get("/v1/host").status_code == 200
    assert first._http.delete(f"{TOKENS}/wide").status_code == 200
    answer = first._http.delete(f"{TOKENS}/owner-aaaaaaaaaa")
    assert said(answer) == (401, "invalid_key")
    listed = {x["name"]: x for x in owner(fake).get(TOKENS).json()["tokens"]}
    assert listed["owner-aaaaaaaaaa"]["revokedAt"]
    assert owner(fake).delete(f"{TOKENS}/owner-bbbbbbbbbb").status_code == 200
    assert said(second._http.get("/v1/host")) in ENDED
