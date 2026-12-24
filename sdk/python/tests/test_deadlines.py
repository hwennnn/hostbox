import httpx
import pytest
from hostbox_sdk import Hostbox, Machine, client


def pending(name):
    return {"id": name, "machineId": name, "state": "running"}


@pytest.mark.parametrize(
    "case", ["fork", "success", "failure", "backoff", "retry", "transport", "hint"]
)
def test_wait_deadline(monkeypatch, case):
    now, methods, limits = 0, [], []

    def advance(seconds):
        nonlocal now
        now += seconds

    def respond(request):
        methods.append(request.method)
        if request.method == "POST":
            if case == "fork":
                return httpx.Response(
                    202, json={"operations": [pending("a"), pending("b")]}
                )
            return httpx.Response(202, json=pending("b"))
        limits.append(request.extensions["timeout"]["read"])
        if case == "transport":
            advance(1)
            raise httpx.ReadTimeout("poll expired")
        if case == "hint" and len(limits) == 1:
            error = {"retryable": True, "retryAfterSeconds": 3}
            return httpx.Response(503, json={"error": error})
        if case in ("backoff", "retry") and len(limits) == 1:
            advance(0.95 if case == "backoff" else 0.25)
            return httpx.Response(503, json={"error": {"retryable": True}})
        advance(0.6 if case == "fork" else 0.2 if case == "retry" else 1.1)
        op = pending(request.url.path.split("/")[-1])
        state = "failed" if case == "failure" else "succeeded"
        return httpx.Response(
            200, json=op | {"state": state, "machine": op, "error": {}}
        )

    monkeypatch.setattr(client, "monotonic", lambda: now)
    monkeypatch.setattr(client, "sleep", advance)
    with Hostbox(
        "https://sdk.invalid", "fake", transport=httpx.MockTransport(respond)
    ) as hb:
        if case == "retry":
            assert hb.create(timeout=1).id == "b"
        else:
            with pytest.raises(TimeoutError, match="operation b"):
                if case == "fork":
                    Machine(hb, {"id": "parent"}).fork("kid", 2, timeout=1)
                else:
                    hb.create(timeout=1)
    expected = {"fork": [1, 0.4], "retry": [1, 0.65]}.get(case, [1])
    assert methods == ["POST"] + ["GET"] * len(expected)
    assert limits == pytest.approx(expected)
    if case in ("backoff", "hint"):
        assert now == 1


@pytest.mark.parametrize(
    "timeout, state", [(0, "succeeded"), (0, "running"), (None, "running")]
)
def test_immediate_or_unbounded_wait(timeout, state):
    methods = []

    def respond(request):
        methods.append(request.method)
        if request.method == "GET":
            assert request.url.params["wait"] == "25s"
            assert request.extensions["timeout"]["connect"] == 5
        reply = state if request.method == "POST" else "succeeded"
        return httpx.Response(
            200, json=pending("b") | {"state": reply, "machine": {"id": "b"}}
        )

    with Hostbox(
        "https://sdk.invalid", "fake", transport=httpx.MockTransport(respond)
    ) as hb:
        if timeout == 0 and state == "running":
            with pytest.raises(TimeoutError, match="operation b"):
                hb.create(timeout=timeout)
        else:
            assert hb.create(timeout=timeout).id == "b"
    assert methods == (["POST", "GET"] if timeout is None else ["POST"])


def test_close_slow_poll_between_chunks(monkeypatch):
    now, closed = 0, []

    class Slow(httpx.SyncByteStream):
        def __iter__(self):
            nonlocal now
            for chunk in (b'{"state":', b'"succeeded",', b'"machine":{"id":"b"}}'):
                now += 0.75
                yield chunk

        def close(self):
            closed.append(now)

    def respond(request):
        if request.method == "POST":
            return httpx.Response(202, json=pending("b"))
        assert set(request.extensions["timeout"].values()) == {1}
        return httpx.Response(200, stream=Slow())

    monkeypatch.setattr(client, "monotonic", lambda: now)
    transport = httpx.MockTransport(respond)
    with Hostbox("https://sdk.invalid", "fake", transport=transport) as hb:
        with pytest.raises(TimeoutError, match="operation b"):
            hb.create(timeout=1)
    assert closed == [1.5]
    assert now == 1.5
