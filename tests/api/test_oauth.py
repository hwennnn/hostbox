"""A scripted connector signs in to /mcp as a client on a vendor's servers does:
it finds the sign-in from a 401, registers, sends the owner to the consent page,
trades the code, lists the tools, refreshes, and is cut off by a revoke."""

import base64
import hashlib
import html
import json
import re
import secrets
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from cli_rig import Rig

CALLBACK = "http://127.0.0.1:9/callback"
LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
SERVER = "/.well-known/oauth-authorization-server"
NAVIGATED = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
             "Sec-Fetch-Dest": "document"}  # fmt: skip
HIDDEN = re.compile(r'<input type="hidden" name="([a-z_]+)" value="([^"]*)">')


@pytest.fixture
def daemon(tmp_path):
    rig = Rig(tmp_path).up()
    yield rig
    rig.stop()


def owner_of(rig):
    return (rig.home / ".hostbox" / "token").read_text().strip()


class Connector:
    def __init__(self, url, owner, redirect=CALLBACK):
        self.http = httpx.Client(base_url=url, timeout=30)
        self.owner = {"Authorization": f"Bearer {owner}"}
        self.redirect, self.state = redirect, secrets.token_urlsafe(8)
        self.verifier = secrets.token_urlsafe(48)
        self.issuer, self.resource = url, f"{url}/mcp"
        paths = {"authorization": "authorize", "registration": "register"}
        self.server = {f"{k}_endpoint": f"{url}/{paths.get(k, k)}" for k in (
            "authorization", "token", "registration")}  # fmt: skip
        digest = hashlib.sha256(self.verifier.encode()).digest()
        self.challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()

    def discover(self):
        refused = self.http.post("/mcp", json=LIST)
        assert refused.status_code == 401
        asked = refused.headers["www-authenticate"]
        found = re.fullmatch(r'Bearer resource_metadata="([^"]+)"', asked)
        resource = httpx.get(found[1]).json()
        assert resource["authorization_servers"] == [self.issuer]
        assert resource["resource"] == self.resource
        server = httpx.get(f"{self.issuer}{SERVER}").json()
        assert server["issuer"] == self.issuer
        assert server["code_challenge_methods_supported"] == ["S256"]
        assert self.server.items() <= server.items()
        return server

    def register(self, name="Scripted client", uris=None):
        answer = self.http.post(self.server["registration_endpoint"], json={
            "client_name": name, "redirect_uris": uris or [self.redirect],
            "token_endpoint_auth_method": "none", "response_types": ["code"],
            "grant_types": ["authorization_code", "refresh_token"],
        })  # fmt: skip
        assert answer.status_code == 201, answer.text
        self.client_id = answer.json()["client_id"]
        return self

    def page(self, **changed):
        asked = {
            "response_type": "code", "client_id": self.client_id,
            "redirect_uri": self.redirect, "code_challenge": self.challenge,
            "code_challenge_method": "S256", "state": self.state,
            "resource": self.resource,
        } | changed  # fmt: skip
        endpoint = self.server["authorization_endpoint"]
        return self.http.get(endpoint, params=asked, headers=NAVIGATED)

    def pairing_code(self):
        return self.http.post("/v1/admin/pair", headers=self.owner).json()["code"]

    def decide(self, decision="approve", pairing=None, origin=None, **changed):
        page = self.page(**changed)
        assert page.status_code == 200, page.text
        form = {k: html.unescape(v) for k, v in HIDDEN.findall(page.text)}
        form |= {"decision": decision, "pairing": pairing or self.pairing_code()}
        sent = {"Origin": origin or self.issuer, "Sec-Fetch-Site": "same-origin"}
        endpoint = self.server["authorization_endpoint"]
        return self.http.post(endpoint, data=form, headers=sent)

    def code(self, **changed):
        back = self.decide(**changed)
        assert back.status_code == 303, back.text
        said = parse_qs(urlsplit(back.headers["location"]).query)
        assert said["state"] == [self.state] and said["iss"] == [self.issuer]
        return said["code"][0]

    def token(self, **fields):
        return self.http.post(self.server["token_endpoint"], data=fields)

    def exchange(self, code, **changed):
        return self.token(**{
            "grant_type": "authorization_code", "code": code,
            "redirect_uri": self.redirect, "client_id": self.client_id,
            "code_verifier": self.verifier, "resource": self.resource,
        } | changed)  # fmt: skip

    def refresh(self, value):
        return self.token(
            grant_type="refresh_token", refresh_token=value, client_id=self.client_id,
            resource=self.resource,
        )  # fmt: skip

    def tools(self, access):
        sent = {"Authorization": f"Bearer {access}"}
        return self.http.post("/mcp", json=LIST, headers=sent)

    def tokens(self):
        return self.http.get("/v1/admin/tokens", headers=self.owner).json()["tokens"]


def granted(answer):
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert body["token_type"] == "Bearer" and body["expires_in"] > 0
    assert body["access_token"].startswith("hba_")
    return body["access_token"], body["refresh_token"]


def oauth_error(answer):
    return answer.status_code, answer.json()["error"]


def connected(url, owner, **kwargs):
    return Connector(url, owner, **kwargs).register()


def test_a_foreign_redirect_is_refused_and_never_followed(fake):
    client = connected(fake.server.url, "hbo_t")
    foreign = client.page(redirect_uri="https://elsewhere.example/callback")
    assert foreign.status_code == 400 and "location" not in foreign.headers
    code = client.code()
    moved = client.exchange(code, redirect_uri="http://127.0.0.1:9/other")
    assert oauth_error(moved) == (400, "invalid_grant")


def test_a_connector_signs_in_lists_tools_refreshes_and_a_revoke_ends_it(daemon):
    client = Connector(daemon.url, owner_of(daemon))
    client.discover()
    client.register()
    page = client.page()
    assert "Scripted client" in page.text and "127.0.0.1" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    access, refresh = granted(client.exchange(client.code()))
    listed = client.tools(access)
    assert listed.status_code == 200 and listed.json()["result"]["tools"]
    (token,) = [x for x in client.tokens() if x["name"].startswith("oauth-")]
    assert (token["scope"], token["maxMachines"]) == ("own", 4)

    again, refresh_again = granted(client.refresh(refresh))
    assert again != access and refresh_again != refresh
    assert client.tools(access).status_code == 401
    assert client.tools(again).status_code == 200

    gone = client.http.delete(f"/v1/admin/tokens/{token['id']}", headers=client.owner)
    assert gone.status_code == 200
    refused = client.tools(again)
    assert refused.status_code == 401
    assert "resource_metadata=" in refused.headers["www-authenticate"]
    assert oauth_error(client.refresh(refresh_again)) == (400, "invalid_grant")


def test_a_refresh_token_used_twice_ends_the_sign_in(fake):
    client = connected(fake.server.url, "hbo_t")
    _, refresh = granted(client.exchange(client.code()))
    again, _ = granted(client.refresh(refresh))
    assert oauth_error(client.refresh(refresh)) == (400, "invalid_grant")
    assert client.http.get("/v1/host", headers={"Authorization": f"Bearer {again}"}
                           ).status_code == 401  # fmt: skip


def test_a_wrong_verifier_is_refused(fake):
    client = connected(fake.server.url, "hbo_t")
    code = client.code()
    wrong = client.exchange(code, code_verifier=secrets.token_urlsafe(48))
    assert oauth_error(wrong) == (400, "invalid_grant")
    assert oauth_error(client.exchange(code)) == (400, "invalid_grant")
    assert client.tokens() == []


def test_a_code_used_twice_is_refused_and_ends_what_it_made(fake):
    client = connected(fake.server.url, "hbo_t")
    code = client.code()
    access, _ = granted(client.exchange(code))
    assert oauth_error(client.exchange(code)) == (400, "invalid_grant")
    sent = {"Authorization": f"Bearer {access}"}
    assert client.http.get("/v1/host", headers=sent).status_code == 401


def test_an_expired_code_is_refused(fake, monkeypatch):
    monkeypatch.setattr("hostbox.api.oauth.CODE_SECONDS", 0)
    client = connected(fake.server.url, "hbo_t")
    assert oauth_error(client.exchange(client.code())) == (400, "invalid_grant")


def test_an_approval_goes_back_with_a_code_and_the_state(fake):
    client = connected(fake.server.url, "hbo_t")
    page = client.page()
    assert "Scripted client" in page.text and "127.0.0.1" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert len(client.code()) == 43


def test_consent_needs_the_owners_code_and_its_own_page(fake):
    client = connected(fake.server.url, "hbo_t")
    wrong = client.decide(pairing="AAAA-AAAA")
    assert wrong.status_code == 401 and "location" not in wrong.headers
    forged = client.decide(origin="https://elsewhere.example")
    assert forged.status_code == 403 and "location" not in forged.headers
    denied = client.decide("deny")
    said = parse_qs(urlsplit(denied.headers["location"]).query)
    assert denied.status_code == 303 and said["error"] == ["access_denied"]
    assert client.tokens() == []


def test_a_request_without_pkce_or_for_another_resource_goes_back_refused(fake):
    client = connected(fake.server.url, "hbo_t")
    for changed in ({"code_challenge_method": "plain"},
                    {"resource": "https://elsewhere.example/mcp"}):  # fmt: skip
        back = client.page(**changed)
        assert back.status_code == 303
        assert "error" in parse_qs(urlsplit(back.headers["location"]).query)


def test_a_registration_is_its_own_client_id_and_keeps_nothing(fake):
    client = Connector(fake.server.url, "hbo_t")
    sent = client.http.post("/register", json={
        "client_name": "A  client\n", "redirect_uris": [CALLBACK], "scope": "x",
    })  # fmt: skip
    body = sent.json()
    assert sent.status_code == 201 and body["client_id"].startswith("hbc_")
    assert body["client_name"] == "A client" and body["redirect_uris"] == [CALLBACK]
    assert body["token_endpoint_auth_method"] == "none"


def test_a_redirect_that_is_not_https_or_loopback_is_refused(fake):
    client = Connector(fake.server.url, "hbo_t")
    for uri in ("http://elsewhere.example/cb", "https://a.example/cb#x", "ftp://a/b"):
        refused = client.http.post("/register", json={"redirect_uris": [uri]})
        assert oauth_error(refused) == (400, "invalid_redirect_uri")
    for body in ([], {"redirect_uris": [CALLBACK], "client_name": "x" * 65}):
        refused = client.http.post("/register", json=body)
        assert oauth_error(refused) == (400, "invalid_client_metadata")


def test_the_metadata_names_this_host(fake):
    client = Connector(fake.server.url, "hbo_t")
    server = client.discover()
    root = httpx.get(f"{client.issuer}/.well-known/oauth-protected-resource").json()
    assert root["resource"] == client.resource
    assert server["grant_types_supported"] == ["authorization_code", "refresh_token"]
    assert server["token_endpoint_auth_methods_supported"] == ["none"]
    assert server["authorization_response_iss_parameter_supported"] is True


def test_resource_is_needed_at_authorize_and_its_path_matched_exactly(daemon):
    c = Connector(daemon.url, owner_of(daemon))
    c.discover()
    c.register()
    for resource in (None, f"{c.resource}/", f"{daemon.url}/MCP", f"{c.resource}?x"):
        page = c.page(resource=resource)
        assert page.status_code == 303, (resource, page.text)
        assert parse_qs(urlsplit(page.headers["location"]).query)["error"] == [
            "invalid_target"]
    shouted = c.resource.upper().replace("/MCP", "/mcp")  # scheme and host in any case
    assert c.page(resource=shouted).status_code == 200


def test_an_approval_made_before_the_owner_token_changed_trades_for_nothing(daemon):
    c = Connector(daemon.url, owner_of(daemon))
    c.discover()
    code = c.register().code()
    (daemon.home / ".hostbox" / "token").write_text(f"hbo_{'n' * 43}")
    answer = c.exchange(code)
    assert answer.status_code == 400 and answer.json()["error"] == "invalid_grant"
    assert "owner token changed" in answer.json()["error_description"]


def test_a_code_traded_twice_at_once_leaves_no_live_token(monkeypatch):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from starlette.requests import Request

    from hostbox.api import oauth

    revoked, started, go = [], asyncio.Event(), asyncio.Event()
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    tx = SimpleNamespace(revoke_token=lambda made, now: revoked.append(made))

    async def write(step):
        if not started.is_set():  # the first trade's mint waits on the database
            started.set()
            await go.wait()
        return step(tx)

    monkeypatch.setattr(oauth, "owner_token", lambda state: f"hbo_{'o' * 43}")
    monkeypatch.setattr(oauth, "mint", lambda tx, asked, now, until: (
        SimpleNamespace(id="tok_1"), "hba_value"))
    state = SimpleNamespace(store=SimpleNamespace(write=write), grants={},
                            loopback={"127.0.0.1:1"}, owner_since=0)  # fmt: skip
    state.grants[oauth.hashed("the-code")] = oauth.Grant(
        "hbc_x", "client", CALLBACK, challenge.rstrip(b"=").decode(),
        datetime.now(UTC) + timedelta(seconds=60))
    app = SimpleNamespace(state=state)
    form = {"code": "the-code", "code_verifier": verifier, "client_id": "hbc_x",
            "redirect_uri": CALLBACK}  # fmt: skip

    def request():
        scope = {"type": "http", "headers": [(b"host", b"127.0.0.1:1")], "app": app}
        return Request(scope)

    async def both():
        first = asyncio.create_task(oauth.exchange(request(), form))
        await started.wait()
        second = await oauth.exchange(request(), form)
        go.set()
        return await first, second

    first, second = asyncio.run(both())
    assert first.status_code == second.status_code == 400
    assert revoked == ["tok_1"]


def test_a_callback_keeps_the_code_whatever_its_query_and_a_fragment_mark_is_refused():
    from hostbox.api import oauth

    for uri in ("https://client.example/callback#", "https://client.example/cb#x"):
        assert not oauth.redirect_allowed(uri)
    for uri, kept in (("https://client.example/callback?", {}),
                      ("https://client.example/callback?a=1", {"a": ["1"]}),
                      ("https://client.example/callback", {})):  # fmt: skip
        assert oauth.redirect_allowed(uri)
        sent = urlsplit(oauth.back(uri, code="c0de", state="s").headers["location"])
        assert parse_qs(sent.query) == kept | {"code": ["c0de"], "state": ["s"]}
        assert sent.path == "/callback" and not sent.fragment


def test_an_owner_token_changed_during_a_trade_or_refresh_leaves_no_sign_in(
    monkeypatch,
):
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from starlette.requests import Request

    from hostbox.api import oauth

    keys, revoked = iter([]), []
    tx = SimpleNamespace(revoke_token=lambda made, now: revoked.append(made),
                         token_by_ref=lambda ref: None)  # fmt: skip

    async def write(step):
        return step(tx)

    monkeypatch.setattr(oauth, "owner_token", lambda state: next(keys))
    monkeypatch.setattr(oauth, "mint", lambda tx, asked, now, until: (
        SimpleNamespace(id="tok_1"), "hba_value"))
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    state = SimpleNamespace(store=SimpleNamespace(write=write), grants={},
                            loopback={"127.0.0.1:1"}, owner_since=0)  # fmt: skip
    state.grants[oauth.hashed("the-code")] = oauth.Grant(
        "hbc_x", "client", CALLBACK, challenge.rstrip(b"=").decode(),
        datetime.now(UTC) + timedelta(seconds=60))
    scope = {"type": "http", "headers": [(b"host", b"127.0.0.1:1")],
             "app": SimpleNamespace(state=state)}  # fmt: skip
    old, new = f"hbo_{'o' * 43}", f"hbo_{'n' * 43}"
    keys = iter([old, new])  # read before the mint, and after it
    form = {"code": "the-code", "code_verifier": verifier, "client_id": "hbc_x",
            "redirect_uri": CALLBACK}  # fmt: skip
    answer = asyncio.run(oauth.exchange(Request(scope), form))
    assert answer.status_code == 400 and revoked == ["tok_1"]

    held = {"t": "tok_2", "h": "x" * 32, "c": oauth.hashed("hbc_x")[:16],
            "u": 9999999999}  # a refresh token of the live access token
    text = oauth.b64(json.dumps(held).encode())
    tx.token_by_ref = lambda ref: SimpleNamespace(
        id=ref, revoked=False, sha256="x" * 64)
    tx.reissue_token = lambda *a: reissued.append(a[0])
    reissued = []
    keys = iter([old, new])
    form = {"refresh_token": f"hbr_{text}.{oauth.sealed(old, text)}",
            "client_id": "hbc_x"}  # fmt: skip
    answer = asyncio.run(oauth.refresh(Request(scope), form))
    assert answer.status_code == 400 and revoked == ["tok_1", "tok_2"]
    assert reissued == ["tok_2"]  # it passed the reuse check: the rotation ended it
