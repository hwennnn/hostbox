import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace

import pytest

from hostbox.runtime.fake import _finished


@pytest.fixture
def screen(fake):
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    return fake


def test_concurrent_starts_launch_once(screen, monkeypatch):
    """The second start runs once the first has ended, and finds its screen."""
    original, starts, ran = screen.runtime.exec, [], []

    async def slow(instance, spec):
        if spec.argv[0] == "hostbox-desktop" and spec.argv[1].isdigit():
            starts.append(spec.argv)
            await asyncio.sleep(0.1)
        if spec.argv[1:] == ["status"]:
            ran.append(len(starts))
        return await original(instance, spec)

    monkeypatch.setattr(screen.runtime, "exec", slow)
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(
            lambda _: screen.client.desktop("t", {"action": "start"}), range(2)
        ))
    assert answers[0] == answers[1]
    assert len(starts) == 2 and ran == [0, 1, 1], ran  # the second found the screen


@pytest.mark.parametrize(("code", "out"), [(127, b""), (0, b"garbage"), (124, b"")])
def test_an_unknown_status_is_not_reported_as_stopped(screen, monkeypatch, code, out):
    async def broken(instance, spec):
        return _finished(code, out)

    monkeypatch.setattr(screen.runtime, "exec", broken)
    answer = screen.http.post("/v1/machines/t/desktop", json={})
    assert answer.status_code == 503, answer.text
    assert answer.json()["error"]["code"] == "host_unavailable"


def test_desktop_use_touches_activity_and_shares_exec_limits(screen):
    with screen.store.transaction() as tx:
        before = tx.machine(screen.machine["id"]).last_activity_at
    screen.client.desktop("t", {})
    with screen.store.transaction() as tx:
        assert tx.machine(screen.machine["id"]).last_activity_at > before
    for _ in range(8):
        screen.seats.take(screen.machine["id"])
    try:
        for method, tail in (("POST", ""), ("GET", "/screenshot")):
            answer = screen.http.request(method, f"/v1/machines/t/desktop{tail}")
            assert answer.status_code == 429, answer.text
    finally:
        for _ in range(8):
            screen.seats.give_back(screen.machine["id"])


def test_screenshot_checks_the_control_object(screen):
    screen.client.desktop("t", {"action": "start"})
    held = screen.server.app.state.controls[screen.machine["id"]]
    held.controller = "human"
    answer = screen.http.get("/v1/machines/t/desktop/screenshot")
    assert answer.status_code == 409, answer.text
    assert answer.json()["error"]["controller"] == "human"
    assert answer.json()["error"]["since"]
    assert answer.headers["Retry-After"] == "5"


def test_a_stop_has_the_screens_whole_budget_and_nothing_else_does(screen, monkeypatch):
    from hostbox.client import client as module
    from hostbox.runtime.base import SCREEN_SECONDS

    original, given, waited = screen.runtime.exec, {}, {}
    sent = screen.client.request

    async def timed(instance, spec):
        if spec.argv[0] == "hostbox-desktop":
            action = "start" if spec.argv[1].isdigit() else spec.argv[1]
            given[action] = spec.timeout_seconds
        return await original(instance, spec)

    def request(method, path, *, body=None, timeout=None, **rest):
        waited[body["action"]] = module.timed(timeout or module.TIMEOUT)[0]
        return sent(method, path, body=body, timeout=timeout, **rest)

    monkeypatch.setattr(screen.runtime, "exec", timed)
    monkeypatch.setattr(screen.client, "request", request)
    for action in ("start", "status", "stop"):
        screen.client.desktop("t", {"action": action})
    assert given["stop"] == SCREEN_SECONDS
    assert waited["stop"] > SCREEN_SECONDS and waited["start"] == module.TIMEOUT[0]
    assert given["start"] == given["status"] == 30
    assert module.DESKTOP_STOP_SECONDS == SCREEN_SECONDS
