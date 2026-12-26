import socket
from contextlib import ExitStack
from datetime import UTC, datetime
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest
from test_agent_tokens import mint, said
from test_token_ends import HELD

from hostbox.api import limits
from hostbox.api.auth import CALLER, make_session
from hostbox.api.errors import ApiError
from hostbox.api.limits import (
    FAILS_IN_ALL,
    JSON_BODY,
    MINUTE,
    PAIR_BODY,
    RELEASE,
    Limits,
)
from hostbox.api.linger import LINGER_SECONDS
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http

WRONG = f"hba_{'x' * 43}"
SSE = {"Accept": "text/event-stream"}
JSON = {"Content-Type": "application/json", "Idempotency-Key": "k"}
QUOTA, AT_ONCE = (429, "quota_exceeded"), (429, "concurrency_limit")


def guess(rig, address, value=WRONG, **sent):
    headers = {"Authorization": f"Bearer {value}", "X-Forwarded-For": address}
    return rig.http.post("/v1/machines", headers=headers | JSON, **sent)


def chunks(count):
    for _ in range(count):
        yield b" " * 2**16


def soon(call, wanted):
    deadline = monotonic() + 5
    while (got := call()) != wanted and monotonic() < deadline:
        sleep(0.05)
    return got


def test_a_token_past_600_requests_a_minute_is_refused(fake):
    http = mint(fake, "a")._http
    assert [http.get("/v1/host").status_code for _ in range(600)] == [200] * 600
    refused = http.get("/v1/host")
    assert said(refused) == QUOTA
    assert refused.json()["error"]["retryable"]
    assert 0 < int(refused.headers["retry-after"]) <= 60
    assert mint(fake, "b")._http.get("/v1/host").status_code == 200
    assert fake.http.get("/v1/host").status_code == 200


def test_a_route_the_token_may_not_call_spends_its_rate(fake):
    http = mint(fake, "a")._http
    denied = [said(http.get("/metrics")) for _ in range(600)]
    assert denied == [(403, "permission_denied")] * 600
    assert said(http.get("/v1/host")) == QUOTA


def test_a_call_refused_as_one_too_many_at_once_spends_the_rate():
    request = SimpleNamespace(method="GET", url=SimpleNamespace(path="/"), scope={})
    request.headers = {}
    limits, calling, got = Limits(lambda: 0.0), CALLER.set(SimpleNamespace(id="a")), []
    for _ in range(601):
        try:
            got.append(limits.hold(request))
        except ApiError as error:
            got.append(error.code)
    CALLER.reset(calling)
    assert got == [None] * 8 + [Http.CONCURRENCY_LIMIT] * 592 + [Http.QUOTA_EXCEEDED]


def test_a_ninth_call_in_flight_is_refused(fake):
    http = mint(fake, "a", t.TokenScope.ALL)._http
    second = fake.client.settle(fake.client.create({"name": "u"}), 60)
    with ExitStack() as held:
        for machine in [fake.machine, second] * 4:
            path = f"/v1/machines/{machine['id']}/exec"
            opened = http.stream("POST", path, json=HELD, headers=SSE)
            assert held.enter_context(opened).status_code == 200
        refused = http.get("/v1/host")
        assert said(refused) == AT_ONCE
        assert refused.json()["error"]["retryable"]
        assert mint(fake, "b")._http.get("/v1/host").status_code == 200
    assert soon(lambda: http.get("/v1/host").status_code, 200) == 200


def test_a_17th_event_stream_is_refused(fake):
    http = mint(fake, "a")._http
    with ExitStack() as held:
        for _ in range(16):
            opened = held.enter_context(http.stream("GET", "/v1/events/stream"))
            assert opened.status_code == 200
        opened = held.enter_context(http.stream("GET", "/v1/events/stream"))
        assert opened.status_code == 429
        assert opened.read() and said(opened) == AT_ONCE
        assert http.get("/v1/host").status_code == 200
    streamed = lambda: http.stream("GET", "/v1/events/stream")  # noqa: E731
    with ExitStack() as held:
        status = lambda: held.enter_context(streamed()).status_code  # noqa: E731
        assert soon(status, 200) == 200


def test_a_dashboard_session_holds_at_most_16_event_streams(fake):
    def signed_in():
        named = fake.server.app.state.cookie
        cookie = {named: make_session("hbo_t", datetime.now(UTC))}
        host = {"Host": fake.server.url[7:]}
        return httpx.Client(base_url=fake.server.url, headers=host, cookies=cookie)

    with signed_in() as http, signed_in() as other, ExitStack() as held:
        streamed = lambda: http.stream("GET", "/v1/events/stream")  # noqa: E731
        opened = [held.enter_context(streamed()) for _ in range(16)]
        assert [each.status_code for each in opened] == [200] * 16
        refused = held.enter_context(streamed())
        assert refused.status_code == 429
        assert refused.read() and said(refused) == AT_ONCE
        assert http.get("/v1/pool").status_code == 200
        with other.stream("GET", "/v1/events/stream") as theirs:
            assert theirs.status_code == 200
        opened[0].close()
        status = lambda: held.enter_context(streamed()).status_code  # noqa: E731
        assert soon(status, 200) == 200


def test_failed_checks_are_counted_per_address(fake):
    first = [said(guess(fake, "10.0.0.1")) for _ in range(10)]
    assert first == [(401, "invalid_key")] * 10
    refused = guess(fake, "10.0.0.1")
    assert said(refused) == QUOTA
    assert refused.json()["error"]["retryable"]
    assert 0 < int(refused.headers["retry-after"]) <= 60
    bare = {"Host": fake.server.url[7:], "X-Forwarded-For": "10.0.0.1"}
    assert said(httpx.get(f"{fake.server.url}/v1/host", headers=bare)) == QUOTA
    assert said(guess(fake, "10.0.0.2")) == (401, "invalid_key")


def test_failed_checks_over_all_addresses_are_counted(fake):
    each = [said(guess(fake, f"10.1.{n}.1")) for n in range(100)]
    assert each == [(401, "invalid_key")] * 100
    assert said(guess(fake, "10.2.0.1")) == QUOTA


def test_a_good_token_is_never_refused_by_the_failure_count(fake):
    good = mint(fake, "a")
    for _ in range(101):
        guess(fake, "10.0.0.1")
    assert said(guess(fake, "10.0.0.1")) == QUOTA
    assert said(guess(fake, "10.0.0.9")) == QUOTA
    there = {"X-Forwarded-For": "10.0.0.1"}
    assert good._http.get("/v1/host", headers=there).status_code == 200
    assert fake.http.get("/v1/host", headers=there).status_code == 200


def wrong_from(limits, n):
    address = f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"
    request = SimpleNamespace(client=SimpleNamespace(host=address))
    return limits.failed(request, ApiError(Http.INVALID_KEY, "wrong"))


def test_a_new_failure_ban_never_reports_more_than_a_minute():
    now = [200.1]  # Adding 60 then subtracting 200.1 gives 60.00000000000003.
    limiter = Limits(lambda: now[0])
    for _ in range(limits.FAILS_PER_ADDRESS):
        assert wrong_from(limiter, 1).code is Http.INVALID_KEY
    assert wrong_from(limiter, 1).retry_after == MINUTE
    now[0] += MINUTE - 0.25
    assert wrong_from(limiter, 1).retry_after == 1
    now[0] += 0.25
    assert wrong_from(limiter, 1).code is Http.INVALID_KEY


def test_a_full_window_never_reports_more_than_a_minute():
    window = limits.Window(1)
    window.mark(200.1)
    assert window.wait(200.1) == MINUTE
    assert window.wait(200.1 + MINUTE - 0.25) == 1
    assert window.wait(200.1 + MINUTE) == 0


def test_the_addresses_kept_are_bounded_by_the_count_over_all():
    now = [0.0]
    limits = Limits(lambda: now[0])
    for n in range(12_000):
        wrong_from(limits, n)
    assert len(limits.fails) <= FAILS_IN_ALL
    for n in range(12_000):
        now[0] = n / 50
        wrong_from(limits, n)
    assert len(limits.fails) <= FAILS_IN_ALL


def test_an_address_is_forgotten_a_minute_after_its_last_failure():
    now = [0.0]
    limits = Limits(lambda: now[0])
    for n in range(50):
        wrong_from(limits, n)
    now[0] = MINUTE + 1
    assert wrong_from(limits, 50).code is Http.INVALID_KEY
    assert len(limits.fails) == 1


def call(limits, id):
    request = SimpleNamespace(method="GET", url=SimpleNamespace(path="/"))
    request.headers, request.scope = {}, {}
    calling = CALLER.set(SimpleNamespace(id=id))
    limits.hold(request)
    CALLER.reset(calling)
    request.scope[RELEASE]()


def test_a_token_is_forgotten_a_minute_after_its_last_request():
    now = [0.0]
    limits = Limits(lambda: now[0])
    for n in range(1_000):
        call(limits, f"t{n}")
    assert len(limits.rates) == 1_000
    assert limits.held == {False: {}, True: {}}
    now[0] = MINUTE + 1
    call(limits, "late")
    assert list(limits.rates) == ["late"]
    now[0] = 2 * MINUTE + 2
    limits.forget(now[0])
    assert limits.rates == {}


def test_a_json_body_over_1_mib_is_refused_as_it_is_read(fake):
    answer = fake.http.post("/v1/machines", content=chunks(17), headers=JSON)
    assert "content-length" not in answer.request.headers
    assert said(answer) == (413, "too_large")
    whole = fake.http.post("/v1/machines", content=chunks(16), headers=JSON)
    assert said(whole) == (400, "bad_request")


class Endless:
    """A body with no end, which counts what the server took from it."""

    def __init__(self):
        self.sent = 0

    def __iter__(self):
        while self.sent < 2**30:
            self.sent += 2**16
            yield b" " * 2**16


@pytest.mark.parametrize("path", ["/v1/machines", "/v1/pair"])
def test_the_server_stops_reading_a_json_body_past_its_cap(fake, path):
    body = Endless()
    try:
        answer = fake.http.post(path, content=body, headers=JSON, timeout=30)
        assert said(answer) == (413, "too_large")
    except httpx.TransportError:
        pass
    assert body.sent < 16 * 2**20, body.sent


def started(rig, path, length, first, method="POST", token="hbo_t"):
    """A request whose head says `length` and whose body so far is `first`."""
    port = int(rig.server.url.rsplit(":", 1)[-1])
    held = socket.create_connection(("127.0.0.1", port))
    head = (
        f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        f"Authorization: Bearer {token}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {length}\r\n\r\n"
    )
    held.sendall(head.encode() + first)
    return held


def answered_and_closed(held):
    """The whole answer, read to the server's close, which comes sooner than
    uvicorn's own 5 seconds of keep-alive."""
    held.settimeout(2)
    got = b""
    with held:
        while part := held.recv(2**16):
            got += part
    return got


CAPS = [("/v1/machines", JSON_BODY), ("/v1/pair", PAIR_BODY)]


@pytest.mark.parametrize("path, most", CAPS)
def test_a_body_past_its_cap_is_answered_at_once_and_closed(fake, path, most):
    got = answered_and_closed(started(fake, path, 4 * most, b" " * (most + 1)))
    assert got.startswith(b"HTTP/1.1 413 ") and b"too_large" in got
    assert b"connection: close" in got.lower()


def test_a_client_that_sends_on_after_its_answer_is_cut_off(fake):
    held = started(fake, "/v1/pair", 2**30, b" " * (PAIR_BODY + 1))
    held.settimeout(2)
    assert held.recv(2**16).startswith(b"HTTP/1.1 413 ")
    deadline = monotonic() + LINGER_SECONDS + 3
    with held, pytest.raises(OSError):
        while monotonic() < deadline:
            held.sendall(b" " * 2**10)
            sleep(0.05)


def test_a_body_that_does_not_arrive_in_time_is_refused_and_closed(fake, monkeypatch):
    monkeypatch.setattr(limits, "BODY_SECONDS", 0.5)
    got = answered_and_closed(started(fake, "/v1/machines", 100, b"{"))
    assert got.startswith(b"HTTP/1.1 400 ") and b"bad_request" in got
    assert b"connection: close" in got.lower()


@pytest.mark.parametrize("unread", ["wrong token", "upload over 1 GiB"])
def test_an_answer_before_the_body_ends_closes_the_connection(fake, unread):
    if unread == "wrong token":
        held = started(fake, "/v1/machines", 2**30, b" " * 2**10, token=WRONG)
    else:
        path = f"/v1/machines/{fake.machine['id']}/files?path=/data/f"
        held = started(fake, path, 2**30 + 1, b" " * 2**10, method="PUT")
    got = answered_and_closed(held)
    assert got.startswith((b"HTTP/1.1 401 ", b"HTTP/1.1 413 "))
    assert b"connection: close" in got.lower()


def test_the_token_is_checked_before_the_body_is_read(fake):
    assert said(guess(fake, "10.0.0.1", content=chunks(17))) == (401, "invalid_key")
