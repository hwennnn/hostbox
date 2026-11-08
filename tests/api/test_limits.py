from contextlib import ExitStack
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
from test_agent_tokens import mint, said
from test_token_ends import HELD

from hostbox.api.auth import CALLER
from hostbox.api.errors import ApiError
from hostbox.api.limits import FAILS_IN_ALL, MINUTE, Limits
from hostbox.client.client import LOOPBACK_HOST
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


def test_failed_checks_are_counted_per_address(fake):
    first = [said(guess(fake, "10.0.0.1")) for _ in range(10)]
    assert first == [(401, "invalid_key")] * 10
    refused = guess(fake, "10.0.0.1")
    assert said(refused) == QUOTA
    assert refused.json()["error"]["retryable"]
    assert 0 < int(refused.headers["retry-after"]) <= 60
    bare = {"Host": LOOPBACK_HOST, "X-Forwarded-For": "10.0.0.1"}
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


def test_a_json_body_over_1_mib_is_refused_as_it_is_read(fake):
    answer = fake.http.post("/v1/machines", content=chunks(17), headers=JSON)
    assert "content-length" not in answer.request.headers
    assert said(answer) == (413, "too_large")
    whole = fake.http.post("/v1/machines", content=chunks(16), headers=JSON)
    assert said(whole) == (400, "bad_request")


def test_the_token_is_checked_before_the_body_is_read(fake):
    assert said(guess(fake, "10.0.0.1", content=chunks(17))) == (401, "invalid_key")
