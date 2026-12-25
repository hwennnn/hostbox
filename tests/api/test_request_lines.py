import asyncio
import json
import logging
import re
import socket
from time import monotonic, sleep

from test_logs import mcp, started, stopped

from hostbox.api import journal, limits, wire

BAD = "hba_" + "x" * 43
LINE = r"{} hostbox\.api\.requests: {} {} {} \d+ ms (req_\w{{26}}){}"


def lines(caplog, level=None):
    return [r for r in caplog.records if r.name == journal.LOG.name
            and (level is None or r.levelno >= level)]  # fmt: skip


def line_of(caplog, id, seconds=10):
    """A streamed answer's line is written on its empty last message, which the
    client need not wait for: it has every byte the length named before that."""
    deadline = monotonic() + seconds
    while not any(id in r.getMessage() for r in lines(caplog)):
        assert monotonic() < deadline, f"no line for {id}"
        sleep(0.01)
    return lines(caplog)[-1].getMessage()


def held_end(monkeypatch, seconds=0.3):
    """The server reaches that last message late, as a loaded host makes it."""
    inner = limits.Release.__call__

    async def call(self, scope, receive, send):
        async def sending(message):
            if message["type"] == "http.response.body" and not message.get("body"):
                await asyncio.sleep(0 if message.get("more_body") else seconds)
            await send(message)

        await inner(self, scope, receive, sending)

    monkeypatch.setattr(limits.Release, "__call__", call)


def test_a_request_that_answers_below_400_writes_no_line(tmp_path):
    process, owner, out, err = started(tmp_path)
    try:
        assert owner.request("GET", "/v1/machines")["machines"] == []
        refused = mcp(owner, BAD)
        missing = owner._http.get("/v1/nothing%0A<6>INFO%20forged:%20x?token=hba_q")
        long = owner._http.get(f"/v1/{'a' * 5000}")
    finally:
        stdout, stderr = stopped(process, out, err)
    said = stdout + stderr
    assert 'HTTP/1.1"' not in said and "/v1/machines" not in said, said
    one = LINE.format("INFO", "POST", "/mcp", 401, "$")
    found = [m for x in stderr.splitlines() if (m := re.fullmatch(one, x))]
    assert [m[1] for m in found] == [refused.headers["X-Request-Id"]], stderr
    assert BAD not in said and "hba_q" not in said and "token=" not in said
    forged = r"/v1/nothing\\n<6>INFO forged: x"
    by = " by the owner$"
    assert re.search(LINE.format("INFO", "GET", forged, 404, by), stderr, re.M)
    assert missing.headers["X-Request-Id"] in stderr
    assert not any(x.startswith(("<6>", "INFO forged")) for x in stderr.splitlines())
    cut = [x for x in stderr.splitlines() if long.headers["X-Request-Id"] in x]
    assert len(cut) == 1 and len(cut[0]) < 400 and "a…" in cut[0]


def test_debug_brings_every_request_line_back(tmp_path):
    process, owner, out, err = started(tmp_path, HOSTBOX_LOG_LEVEL="debug")
    try:
        token = owner.create_token({"name": "a", "scope": "own"})
        assert mcp(owner, token["token"]).status_code == 200
        got = owner._http.get("/v1/machines")
    finally:
        stdout, stderr = stopped(process, out, err)
    by_owner = LINE.format("DEBUG", "GET", "/v1/machines", 200, " by the owner$")
    assert re.search(by_owner, stderr, re.M)[1] == got.headers["X-Request-Id"]
    by_agent = f" by token {token['id']}$"
    assert re.search(LINE.format("DEBUG", "POST", "/mcp", 200, by_agent), stderr, re.M)
    assert 'HTTP/1.1"' not in stdout + stderr
    assert token["token"] not in stdout + stderr


def test_a_500_writes_one_error_line_with_the_request_id(fake, monkeypatch, caplog):
    def broken(state):
        raise RuntimeError("a bug")

    monkeypatch.setattr(wire, "host", broken)
    with caplog.at_level(logging.INFO, journal.LOG.name):
        answer = fake.http.get("/v1/host")
    assert answer.status_code == 500
    id = answer.json()["error"]["requestId"]
    [line] = lines(caplog)
    assert line.levelno == logging.ERROR
    assert line.getMessage().startswith("GET /v1/host 500 ")
    assert line.getMessage().endswith(f" ms {id} by the owner")


def test_the_lines_of_failed_requests_are_bounded(fake, monkeypatch, caplog):
    held_end(monkeypatch)
    now = [1000.0]
    monkeypatch.setattr(journal, "monotonic", lambda: now[0])
    sent = {"Authorization": f"Bearer {BAD}"}
    with caplog.at_level(logging.INFO, journal.LOG.name):
        for _ in range(journal.LINES_PER_MINUTE + 15):
            assert fake.http.get("/v1/machines", headers=sent).status_code in (401, 429)
        assert len(lines(caplog)) == journal.LINES_PER_MINUTE
        now[0] += 61
        last = line_of(caplog, fake.http.get("/v1/nothing").headers["X-Request-Id"])
    assert last.startswith("GET /v1/nothing 404 ")
    assert last.endswith("; 15 lines like it were left out in the minute before")
    assert BAD not in caplog.text


def test_a_browser_asking_for_an_icon_writes_no_line(fake, caplog):
    with caplog.at_level(logging.INFO, journal.LOG.name):
        assert fake.http.get("/favicon.ico").status_code == 404
    assert lines(caplog) == []


def test_a_websocket_refused_before_it_is_let_in_is_a_403_not_a_server_error(caplog):
    """A close before the accept is answered 403; one after it is no failure."""
    import asyncio

    from hostbox.api.journal import Logged

    def app(*messages):
        async def run(scope, receive, send):
            for kind in messages:
                await send({"type": kind})

        return Logged(run)

    async def sent(message):
        pass

    scope = {"type": "websocket", "path": "/not-a-route"}
    with caplog.at_level("DEBUG", logger="hostbox.api.requests"):
        asyncio.run(app("websocket.close")(scope, None, sent))
        asyncio.run(app("websocket.accept", "websocket.close")(scope, None, sent))
    lines = [(r.levelname, r.getMessage().split(" ms")[0]) for r in caplog.records]
    assert lines == [
        ("INFO", "GET /not-a-route 403 0"),
        ("DEBUG", "GET /not-a-route 101 0"),
    ]



def upgrade(client, path, protocols, *more, host=None):
    """A WebSocket upgrade, and the server's answer: status, headers, and body."""
    address, port = client.url[7:].rsplit(":", 1)
    sent = [f"GET {path} HTTP/1.1", f"Host: {host or client.url[7:]}",
            "Upgrade: websocket", "Connection: Upgrade", "Sec-WebSocket-Version: 13",
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==",
            f"Sec-WebSocket-Protocol: {protocols}", *more, "", ""]  # fmt: skip
    answer = b""
    with socket.create_connection((address, int(port)), timeout=10) as sock:
        sock.sendall("\r\n".join(sent).encode())
        while chunk := sock.recv(65536):
            answer += chunk
    head, _, body = answer.partition(b"\r\n\r\n")
    status, *fields = head.decode().split("\r\n")
    said = dict(x.lower().split(": ", 1) for x in fields)
    return int(status.split()[1]), said, json.loads(body) if body else None


def test_a_refused_websocket_writes_its_line_and_no_error(tmp_path):
    process, owner, out, err = started(tmp_path)
    port, ticket = "hostbox-port.v1", "hostbox-ticket."
    try:
        made = owner.settle(owner.create({"name": "m", "templateId": "desktop"}))
        path = f"/v1/machines/{made['id']}"
        stale = owner.access(made["id"], 8080)["ticket"]
        ours, wrong = f"{path}/ports/8080", f"{port}, {ticket}x"
        refused = {
            "a wrong ticket": upgrade(owner, ours, wrong),
            "a viewer's": upgrade(owner, f"{path}/vnc", f"hostbox-vnc.v1, {ticket}x"),
            "no machine": upgrade(owner, "/v1/machines/m_none/ports/8080", wrong),
            "no subprotocol": upgrade(owner, ours, ticket + stale),
            "a page's": upgrade(owner, ours, wrong, "Origin: https://example.com"),
            "another host": upgrade(owner, ours, wrong, host="example.com"),
        }
        owner.settle(owner.act(made["id"], "stop"))
        refused["stopped"] = upgrade(owner, ours, f"{port}, {ticket}{stale}")
        refused["no route"] = upgrade(owner, "/v1/nothing", port)
    finally:
        stdout, stderr = stopped(process, out, err)
    statuses = {why: status for why, (status, _, _) in refused.items()}
    assert statuses == {
        "a wrong ticket": 401, "a viewer's": 401, "no machine": 401,
        "no subprotocol": 400, "a page's": 403, "another host": 403, "stopped": 409,
        "no route": 403,
    }  # fmt: skip
    said = stdout + stderr
    planted = "ERROR root: holder pass failed"  # LAUNCH logs it on purpose.
    errors = [x for x in said.splitlines() if x.startswith(("ERROR", "CRITICAL"))]
    assert errors == [planted], said
    for why, (status, headers, body) in refused.items():
        id = body["error"]["requestId"] if body else "-"
        assert headers.get("x-request-id", "-") == id, why
        mine = [x for x in stderr.splitlines() if x.endswith(f" ms {id}")]
        assert len(mine) == 1 and f" {status} " in mine[0], (why, stderr)
