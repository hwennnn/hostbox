import asyncio
import hashlib
import json
import secrets
import socket
import threading
from contextlib import suppress
from datetime import UTC, datetime
from functools import partial
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest
from anyio import to_thread
from starlette.requests import Request

from hostbox.api.app import create_app
from hostbox.api.auth import CALLER
from hostbox.api.mcp import Leaves, serve
from hostbox.client.client import Client
from hostbox.daemon import host_from
from hostbox.domain import types as t
from hostbox.mcp.tools import SCOPED
from hostbox.runtime.fake import COUNTER
from hostbox.store.store import Store

LOOPBACK = "127.0.0.1:8817"
OVER_2_MIB = 2 * 2**20 + 1
UNREAD = (
    "POST /mcp HTTP/1.1\r\nHost: {}\r\nAuthorization: Bearer hba_nope\r\n"
    "Content-Type: application/json\r\nContent-Length: 1000\r\n\r\n"
)


def mint(hostbox, scope="own", machine=None):
    value = f"hba_{secrets.token_urlsafe(32)}"
    store = Store(hostbox.home / ".hostbox" / "hostbox.sqlite3")
    with store.transaction() as tx:
        tx.insert_token(t.Token(
            id=f"tok_{scope}", name=scope, scope=t.TokenScope(scope),
            machine_id=machine, max_machines=4,
            sha256=hashlib.sha256(value.encode()).hexdigest(),
            created=datetime.now(UTC), expires=None, last_used=None, revoked=None,
        ))  # fmt: skip
    store.close()
    return value


def owner(hostbox):
    return (hostbox.home / ".hostbox" / "token").read_text().strip()


def remote(hostbox, token=None, **headers):
    served = hostbox.url.removeprefix("http://")
    sent = {"Host": served} | ({"Authorization": f"Bearer {token}"} if token else {})
    return httpx.Client(base_url=hostbox.url, headers=sent | headers, timeout=60)


def rpc(http, method, **params):
    sent = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    response = http.post("/mcp", json=sent)
    assert response.status_code == 200, response.text
    return response.json()


def call(http, name, /, **arguments):
    result = rpc(http, "tools/call", name=name, arguments=arguments)["result"]
    return result["isError"], json.loads(result["content"][0]["text"])


def listed(http):
    return {tool["name"]: tool for tool in rpc(http, "tools/list")["result"]["tools"]}


def refusal(response):
    return response.status_code, response.json()["error"]["code"]


def test_a_plain_http_client_creates_execs_and_deletes(hostbox):
    http = remote(hostbox, mint(hostbox))
    asked = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}
    assert rpc(http, "initialize", **asked)["result"]["serverInfo"]["name"] == "hostbox"
    done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    assert http.post("/mcp", json=done).status_code == 202
    failed, made = call(http, "create_machine", name="far", wait_seconds=60)
    assert not failed and made["state"] == "running", made
    assert made["tokenId"] == "tok_own"
    failed, ran = call(http, "exec", machine="far", cmd="echo hi")
    assert not failed and ran["guestOutput"]["stdout"] == "hi\n", ran
    failed, gone = call(http, "delete_machine", machine="far", confirm="far")
    assert not failed and gone == {"deleted": True}, gone


def test_create_machine_requires_allowlist_and_permission_to_select_secrets(hostbox):
    hosts = ["api.example.test"]
    secret = {"value": "fixture-only", "hosts": hosts}
    client = Client(hostbox.url, owner(hostbox))
    try:
        client.put_secret("KEY", secret)
    finally:
        client.close()
    args = {"secrets": ["KEY"], "desiredState": "stopped"}
    with remote(hostbox, mint(hostbox, "all")) as admin:
        failed, error = call(admin, "create_machine", **args)
        assert failed and error["code"] == "bad_request"
        args["egress"] = {"mode": "allowlist", "hosts": hosts}
        failed, made = call(admin, "create_machine", **args)
        assert not failed and made["secrets"] == ["KEY"]
        assert secret["value"] not in json.dumps(made)
    with remote(hostbox, mint(hostbox, "own")) as limited:
        failed, error = call(limited, "create_machine", **args)
        assert failed and error["code"] == "permission_denied"
        assert "may not name a secret" in error["message"]


def test_an_owner_token_is_refused(hostbox):
    answer = remote(hostbox, owner(hostbox)).post("/mcp", json={})
    assert refusal(answer) == (403, "permission_denied")


def test_no_token_is_asked_for_one(hostbox):
    answer = remote(hostbox).post("/mcp", json={})
    assert refusal(answer) == (401, "missing_key")
    said = 'Bearer resource_metadata="http://{}/.well-known/oauth-protected-resource/mcp"'
    assert answer.headers["WWW-Authenticate"] == said.format(hostbox.url[7:])


def test_a_pairing_code_is_not_a_credential(hostbox):
    code = Client(hostbox.url, owner(hostbox)).make_pair_code()["code"]
    answer = remote(hostbox, code).post("/mcp", json={})
    assert refusal(answer) == (401, "invalid_key")
    paired = Client(hostbox.url, None).pair(code)["token"]
    assert paired.startswith("hba_") and paired != owner(hostbox)


def test_a_cross_origin_request_is_refused(hostbox):
    http = remote(hostbox, mint(hostbox), Origin="https://example.com")
    assert refusal(http.post("/mcp", json={})) == (403, "permission_denied")


def test_a_wrong_host_is_refused(hostbox):
    http = remote(hostbox, mint(hostbox), Host="evil.example:8817")
    assert refusal(http.post("/mcp", json={})) == (403, "permission_denied")


def test_the_token_is_checked_before_the_body_is_read(hostbox):
    with socket.create_connection(("127.0.0.1", int(hostbox.url.rsplit(":")[-1]))) as s:
        s.settimeout(10)
        s.sendall(UNREAD.format(hostbox.url.removeprefix("http://")).encode())
        assert s.recv(4096).startswith(b"HTTP/1.1 401 ")


def test_a_body_over_2_mib_is_refused(hostbox):
    http = remote(hostbox, mint(hostbox), **{"Content-Type": "application/json"})
    assert refusal(http.post("/mcp", content=b" " * OVER_2_MIB)) == (413, "too_large")
    assert http.post("/mcp", content=b" " * (OVER_2_MIB - 1)).status_code == 400


def test_get_and_delete_are_405(hostbox):
    http = remote(hostbox, mint(hostbox))
    assert http.get("/mcp").status_code == 405
    assert http.delete("/mcp").status_code == 405


def test_it_offers_the_same_tools_as_stdio(hostbox, admin):
    assert listed(remote(hostbox, mint(hostbox, "all"))) == admin.tools()


def test_a_token_sees_only_the_tools_it_may_call(hostbox, admin):
    every = set(admin.tools())
    assert set(listed(remote(hostbox, mint(hostbox)))) == every - {
        "drain_host",
        "reap_now",
        "list_secrets",
        "delete_secret",
        "list_audit",
    }
    made = admin.tool("create_machine", name="mine")
    pinned = remote(hostbox, mint(hostbox, "machine", made["id"]))
    assert set(listed(pinned)) == set(SCOPED)


def test_a_token_reaches_only_its_machine(hostbox, admin):
    admin.tool("create_machine", name="other")
    mine = admin.tool("create_machine", name="mine")
    pinned = remote(hostbox, mint(hostbox, "machine", mine["id"]))
    failed, ran = call(pinned, "exec", cmd="echo mine")
    assert not failed and ran["guestOutput"]["stdout"] == "mine\n", ran
    failed, made = call(remote(hostbox, mint(hostbox)), "get_machine", machine="other")
    assert failed and made["code"] == "not_found", made


def test_every_call_is_logged_with_the_token_id(hostbox):
    token = mint(hostbox)
    answer = remote(hostbox, token).post("/mcp", json={"jsonrpc": "2.0", "id": 1})
    hostbox.stop()
    lines = hostbox.process.stderr.read().splitlines()
    (line,) = [line for line in lines if answer.headers["X-Request-Id"] in line]
    assert "tok_own" in line
    assert token not in "\n".join(lines)


def test_a_caller_that_leaves_ends_its_command(hostbox):
    token = mint(hostbox)
    http = remote(hostbox, token)
    call(http, "create_machine", name="far", wait_seconds=60)
    asked = {"name": "exec", "arguments": {"machine": "far", "cmd": COUNTER}}
    sent = json.dumps(dict(jsonrpc="2.0", id=1, method="tools/call", params=asked))
    head = UNREAD.format(hostbox.url.removeprefix("http://"))
    head = head.replace("hba_nope", token).replace("1000", str(len(sent)))
    counted = partial(call, http, "exec", machine="far", cmd="cat /data/count")
    before, deadline = None, monotonic() + 10
    with socket.create_connection(("127.0.0.1", int(hostbox.url.rsplit(":")[-1]))) as s:
        s.sendall((head + sent).encode())
        while not counted()[1]["guestOutput"]["stdout"] and monotonic() < deadline:
            sleep(0.1)
    while (now := counted()[1]["guestOutput"]) != before and monotonic() < deadline:
        before = now
        sleep(0.3)
    assert now["stdout"] and now == before, "the command outlived its caller"


def test_calls_are_rate_limited_per_token(hostbox):
    lines = []
    read = threading.Thread(target=lambda: lines.extend(hostbox.process.stderr))
    read.start()
    http = remote(hostbox, mint(hostbox))
    ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert {http.post("/mcp", json=ping).status_code for _ in range(599)} == {200}
    failed, answer = call(http, "list_machines")
    assert not failed, answer
    refused = http.post("/mcp", json=ping)
    assert refusal(refused) == (429, "quota_exceeded")
    hostbox.stop()
    read.join()
    called, failed = [line for line in lines if refused.headers["X-Request-Id"] in line]
    assert "hostbox.api.auth" in called and "tok_own" in called
    assert " 429 " in failed and failed.endswith(" by token tok_own\n")


def test_a_tool_waiting_for_a_worker_never_starts_once_its_caller_left():
    ran, free = [], threading.Event()

    async def waiting():
        to_thread.current_default_thread_limiter().total_tokens = 1
        CALLER.set(SimpleNamespace(id="tok", scope=t.TokenScope.OWN, machine_id=None))
        busy = asyncio.ensure_future(to_thread.run_sync(free.wait))
        await asyncio.sleep(0.05)
        app = SimpleNamespace(state=SimpleNamespace(mcp=lambda *_: ran.append(1)))
        sent = iter(({"type": "http.request", "body": b"{}"},))

        async def receive():
            return next(sent, None) or {"type": "http.disconnect"}

        try:
            return (await asyncio.wait_for(serve(Request({
                "type": "http", "method": "POST", "path": "/mcp", "server": ("h", 1),
                "headers": [(b"authorization", b"Bearer hba_x")],
                "state": {"id": "req"}, "app": app,
            }, receive)), 3)).status_code  # fmt: skip
        finally:
            free.set()
            await busy
            await to_thread.run_sync(lambda: None)

    assert asyncio.run(waiting()) == 204
    assert ran == [], "the tool ran after its caller left"


def held_at(tmp_path, where):
    """Sends one call through the whole app on a real token, holds it at `where`,
    and revokes the token. Returns how long the call outlived it, what was sent,
    how many calls the token still holds, whether the tool ran, and whether the
    tool's requests were ended."""
    store, value = Store(tmp_path / "db"), f"hba_{secrets.token_urlsafe(32)}"
    with store.transaction() as tx:
        tx.insert_token(t.Token(
            id="tok_own", name="own", scope=t.TokenScope.OWN, machine_id=None,
            max_machines=4, sha256=hashlib.sha256(value.encode()).hexdigest(),
            created=datetime.now(UTC), expires=None, last_used=None, revoked=None,
        ))  # fmt: skip
    reached, left, ran = threading.Event(), threading.Event(), []

    def tool(*args):
        ran.append(1)
        if where == "tool":
            args[-1].add(left.set)
            reached.set()
            left.wait(10)
        return {"jsonrpc": "2.0", "id": 1, "result": {}}, 200

    app = create_app(store, None, host_from({}), "hbo_t", mcp=tool)
    app.state.reconciler.first_look.set()  # no lifespan runs here to look
    body = b'{"jsonrpc": "2.0", "id": 1, "method": "ping"}'
    cut = 5 if where == "body" else len(body)
    chunks = [
        {"type": "http.request", "body": body[:cut], "more_body": cut < len(body)}
    ]
    sent, free = [], threading.Event()

    async def receive():
        if chunks:
            return chunks.pop()
        if where == "body":
            reached.set()
        await asyncio.Event().wait()

    async def send(message):
        sent.append(message)
        if where == "answer" and message["type"] == "http.response.body":
            reached.set()
            await asyncio.Event().wait()

    async def calling():
        if where == "worker":
            to_thread.current_default_thread_limiter().total_tokens = 1
            busy = asyncio.ensure_future(to_thread.run_sync(free.wait))
        call = asyncio.ensure_future(app({
            "type": "http", "method": "POST", "path": "/mcp", "raw_path": b"/mcp",
            "query_string": b"", "root_path": "", "scheme": "http",
            "server": ("127.0.0.1", 8817), "client": ("127.0.0.1", 1),
            "headers": [
                (b"host", LOOPBACK.encode()), (b"content-type", b"application/json"),
                (b"authorization", f"Bearer {value}".encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }, receive, send))  # fmt: skip
        await asyncio.sleep(0.3)
        assert where == "worker" or reached.is_set(), f"never waited at {where}"
        with store.transaction() as tx:
            tx.revoke_token("tok_own", datetime.now(UTC))
        started = monotonic()
        with suppress(TimeoutError):
            await asyncio.wait_for(call, 3)
        took = monotonic() - started
        free.set()
        if where == "worker":
            await busy
        return took

    took = asyncio.run(calling())
    left.set()
    held = app.state.limits.held[False]["tok_own"]
    store.close()
    return took, sent, held, ran, left.is_set()


@pytest.mark.parametrize("where", ["body", "worker", "tool", "answer"])
def test_a_revoked_token_ends_its_call_wherever_it_waits(tmp_path, where):
    took, sent, held, ran, ended = held_at(tmp_path, where)
    assert took < 1, f"the call outlived its token by {took:.1f}s"
    assert held == 0, "the call still holds its place"
    if where == "answer":
        assert sent[0]["status"] == 200, sent[0]
        assert [m["type"] for m in sent] == [
            "http.response.start",
            "http.response.body",
        ]
        return
    assert sent[0]["status"] == 401
    assert json.loads(sent[1]["body"])["error"]["code"] == "invalid_key"
    assert ran == [] if where in ("body", "worker") else ended


def test_a_leave_added_after_the_caller_left_runs_at_once():
    leaves, ran = Leaves(), []
    leaves.leave()
    leaves.add(lambda: ran.append(1))
    assert ran == [1]
