import asyncio
import random
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from hostbox.api.auth import CALLER
from hostbox.api.desktop import changed, script, unheld
from hostbox.api.errors import ApiError
from hostbox.api.wire import Desktop
from hostbox.client.client import Client, HostboxError
from hostbox.desktop.control import Control, Controls
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime.base import INPUT, ExitStatus
from hostbox.runtime.fake import _finished, _Process
from hostbox.store.store import Store

KEY = {"type": "key", "keys": ["ctrl", "l"]}
T0 = datetime(2026, 11, 20, 12, tzinfo=UTC)
AT, LAPSED = "2026-11-20T12:00:00Z", "2026-11-20T12:00:30"


@pytest.fixture
def screen(fake):
    state = fake.server.app.state
    state.templates = [replace(state.templates[0], desktop=True)]
    fake.clock = [T0]
    state.controls.clock = lambda: fake.clock[0]
    fake.client.desktop("t", {"action": "start"})
    made = fake.client.create_token({"name": "a", "scope": "all", "expiresInDays": 1})
    fake.agent = Client(fake.server.url, made["token"])
    return fake


def code(call) -> dict:
    with pytest.raises(HostboxError) as no:
        call()
    return no.value.error


def act(client, body=KEY):
    return client.request("POST", "/v1/machines/t/desktop/actions", body=body)


def test_a_takeover_blinds_the_agent_until_the_hand_back(screen):
    owner, agent = screen.client, screen.agent
    taken = owner.desktop("t", {"action": "takeover"})
    assert (taken["controller"], taken["yours"], taken["controllerSince"]) == (
        "human", True, AT)
    assert agent.desktop("t", {})["yours"] is False
    for call in (lambda: agent.screenshot("t"), lambda: act(agent)):
        held = code(call)
        assert (held["code"], held["retryAfterSeconds"]) == ("control_held", 5)
        assert held["controller"] == "human" and "hand" in held["message"]
    denied = code(lambda: agent.desktop("t", {"action": "handback"}))
    assert denied["code"] == "permission_denied"
    assert owner.desktop("t", {"action": "handback"})["controller"] == "agent"
    assert agent.screenshot("t").startswith(b"\x89PNG")
    assert act(agent, {"type": "type", "text": "-hi there"}) == {"ok": True}
    assert owner.desktop("t", {"action": "stop"})["controller"] == "agent"
    off = code(lambda: owner.desktop("t", {"action": "takeover"}))
    assert off["code"] == "desktop_not_running"


def test_a_person_who_walks_away_loses_control_after_30_seconds(screen):
    screen.client.desktop("t", {"action": "takeover"})
    screen.clock[0] = T0 + timedelta(seconds=29)
    assert code(lambda: screen.agent.screenshot("t"))["code"] == "control_held"
    screen.clock[0] = T0 + timedelta(seconds=31)
    back = screen.agent.desktop("t", {})
    assert (back["controller"], back["controllerSince"]) == ("agent", f"{LAPSED}Z")
    assert screen.agent.screenshot("t").startswith(b"\x89PNG")


@pytest.mark.parametrize("call", ["screenshot", "action"])
def test_a_takeover_kills_the_agent_call_in_flight_first(screen, monkeypatch, call):
    original, killed, loop = screen.runtime.exec, [], []

    async def slow(instance, spec):
        if spec.argv[1:] != ["screenshot"] and spec.argv[0] != "xdotool":
            return await original(instance, spec)
        process = _Process(b"\x89PNG\r\n\x1a\n a password on the screen")
        process.stop = lambda: killed.append(True)
        loop.append(True)
        return process

    monkeypatch.setattr(screen.runtime, "exec", slow)
    with ThreadPoolExecutor(1) as pool:
        agent = screen.agent
        did = (lambda: agent.screenshot("t")) if call == "screenshot" else (
            lambda: act(agent))
        typing = pool.submit(code, did)
        while not loop and not typing.done():
            pass
        taken = screen.client.desktop("t", {"action": "takeover"})
        assert killed and taken["controller"] == "human"
        assert typing.result()["code"] == "control_held"
    assert screen.server.app.state.controls[screen.machine["id"]].may_act("owner", T0)


@pytest.mark.parametrize("call", ["screenshot", "action"])
def test_a_takeover_while_the_agent_waits_refuses_its_call(screen, monkeypatch, call):
    """Admitted after an early hand back, the call waits for the first takeover to end
    the agent's input; a second takeover lands meanwhile, so the call must not run."""
    real, ran = screen.runtime.exec, []
    ending, release = threading.Event(), threading.Event()

    async def pauses(instance, spec):
        if spec.argv[-1] == INPUT and not ending.is_set():
            ending.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        elif spec.argv[0] == "xdotool" or spec.argv[1:] == ["screenshot"]:
            ran.append(spec.argv)
        return await real(instance, spec)

    monkeypatch.setattr(screen.runtime, "exec", pauses)
    owner, agent = screen.client, screen.agent
    did = (lambda: agent.screenshot("t")) if call == "screenshot" else (
        lambda: act(agent))
    control = screen.server.app.state.controls[screen.machine["id"]]
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(owner.desktop, "t", {"action": "takeover"})
        assert ending.wait(5)
        owner.desktop("t", {"action": "handback"})
        waiting = pool.submit(code, did)
        while not control.ended._waiters and not waiting.done():
            time.sleep(0.01)
        assert owner.desktop("t", {"action": "takeover"})["controller"] == "human"
        release.set()
        first.result()
        assert waiting.result()["code"] == "control_held"
    assert not ran


def test_an_agent_asks_for_a_person_and_the_hand_back_answers(screen):
    agent = screen.agent
    assert code(lambda: agent.desktop("t", {"action": "request_human"}))["code"] == (
        "bad_request")
    asked = agent.desktop("t", {"action": "request_human", "reason": "a passkey"})
    assert asked["humanRequested"] == {"reason": "a passkey", "at": AT}
    assert agent.desktop("t", {"action": "clear_request"})["humanRequested"] is None
    agent.desktop("t", {"action": "request_human", "reason": "a CAPTCHA"})
    screen.client.desktop("t", {"action": "takeover"})
    assert "request_human" in code(lambda: agent.screenshot("t"))["message"]
    assert screen.client.desktop("t", {"action": "handback"})["humanRequested"] is None


def test_actions_are_checked_before_they_reach_the_guest(screen):
    for body, said in (({"type": "click"}, "x"), ({"type": "scroll"}, "direction"),
                       ({"type": "key", "keys": []}, "keys")):  # fmt: skip
        assert said in code(lambda b=body: act(screen.agent, b))["message"]
    opened = code(lambda: act(screen.agent, {"type": "open", "url": "x"}))
    assert opened["code"] == "feature_disabled"
    screen.client.desktop("t", {"action": "stop"})
    assert code(lambda: act(screen.agent))["code"] == "desktop_not_running"


def test_exactly_one_side_holds_control_under_any_order_of_events():
    """Takeovers race, hand-backs race lapses, and viewers open and close."""
    sessions = ("owner", "dash", "other")
    for seed in range(300):
        pick, now = random.Random(seed), T0
        control, waiting = Control("i", now), []
        for _ in range(40):
            session, step = pick.choice(sessions), pick.randrange(6)
            if step == 0:
                waiting.append(control.take(session, now))
            elif step == 1 and waiting:
                control.ready(waiting.pop(pick.randrange(len(waiting))))
            elif step == 2:
                control.give(session, now)
            elif step == 3:
                control.opened(session)
            elif step == 4 and control.viewers[session]:
                control.closed(session, now)
            now += timedelta(seconds=pick.choice((0, 1, 10, 29, 31)))
            people = [s for s in sessions if control.may_act(s, now)]
            agent = control.settle(now).controller == "agent"
            assert agent == (control.holder is None), (seed, control)
            if control.epoch in waiting:
                assert not agent and not people, (seed, control)
            else:
                assert agent + len(people) == 1, (seed, control)


LEFT = "xdotool type --delay 12 -- hunter2"


def test_a_takeover_ends_agent_input_no_call_knows_of(screen):
    """As after a hostboxd restart: the guest still types, and no handle is held."""
    memory = next(iter(screen.runtime._host.instances.values())).memory
    memory.running[999] = LEFT
    assert screen.client.desktop("t", {"action": "takeover"})["controller"] == "human"
    assert LEFT not in memory.running.values()
    assert screen.server.app.state.controls[screen.machine["id"]].may_act("owner", T0)


def test_input_that_may_still_run_keeps_the_person_waiting(screen, monkeypatch):
    original, control = screen.runtime.exec, screen.server.app.state.controls

    async def survives(instance, spec):
        if spec.argv[-1] == INPUT:
            return _Process(status=ExitStatus(1, None, False, False), ended=_ended())
        return await original(instance, spec)

    monkeypatch.setattr(screen.runtime, "exec", survives)
    for _ in range(2):
        failed = code(lambda: screen.client.desktop("t", {"action": "takeover"}))
        assert failed["code"] == "host_unavailable" and "hand back" in failed["message"]
        assert code(lambda: act(screen.agent))["code"] == "control_held"
        assert not control[screen.machine["id"]].may_act("owner", T0)
    assert screen.client.desktop("t", {"action": "handback"})["controller"] == "agent"
    monkeypatch.setattr(screen.runtime, "exec", original)
    screen.client.desktop("t", {"action": "takeover"})
    assert control[screen.machine["id"]].may_act("owner", T0)


def _ended() -> asyncio.Event:
    ended = asyncio.Event()
    ended.set()
    return ended


class _Engine:
    def __init__(self):
        self.running = {"agent": True}

    async def request(self, method, path):
        if path.startswith("/exec/"):
            return 200, {"Running": self.running.get(path.split("/")[2], False),
                         "ExitCode": 0}  # fmt: skip
        return 200, {"State": {"Running": True, "OOMKilled": False}}


class _Hung(_Process):
    async def kill(self) -> None:
        self.stop()


@pytest.mark.parametrize("way", ["docker", "firecracker", "kill fails"])
def test_a_call_that_returns_is_not_input_that_ended(monkeypatch, tmp_path, way):
    """Docker's 137 while the engine says Running, a dropped vsock, and a kill that
    does nothing: the person's input waits for the guest to say the input ended."""
    from hostbox.api import desktop
    from hostbox.desktop.control import Controls
    from hostbox.runtime import docker, firecracker
    from hostbox.store.store import Store

    monkeypatch.setattr(desktop, "SECONDS", 0.2)
    killed, confirms = [], []

    class Runtime:
        engine = _Engine()

        async def capture(self, *args):
            killed.append(args)

        async def exec(self, instance, spec):
            if spec.argv[-1] == INPUT:
                assert spec.user == "desktop"
                confirms.append(spec)
                status = ExitStatus(int(len(confirms) < 2), None, False, False)
                return _Process(status=status, ended=_ended())
            reader, close = asyncio.StreamReader(), SimpleNamespace(
                close=lambda: None, is_closing=lambda: True)
            reader.feed_eof()
            if way == "docker":
                return docker._Exec(self, "c", "desktop", spec, "agent", "k", reader,
                                    close)
            if way == "firecracker":
                return firecracker._Exec(reader, close, spec.timeout_seconds)
            return _Hung(stop=lambda: killed.append(True))

    async def run():
        CALLER.set(None)
        controls, store = Controls(), Store(tmp_path / "db")
        control, machine = controls.of("m", "i"), SimpleNamespace(instance_id="i")
        state = SimpleNamespace(store=store, controls=controls, runtime=Runtime())
        admitted = control, control.epoch
        typing = asyncio.create_task(script(state, machine, "xdotool", "type", "--",
                                            "hi", admitted=admitted))  # fmt: skip
        while way == "kill fails" and not control.acting:
            await asyncio.sleep(0)
        if way != "kill fails":
            assert (await typing)[0] == 137
        takeover = Desktop(action="takeover")
        with pytest.raises(ApiError) as failed:
            await changed(state, control, takeover, "owner", machine)
        assert failed.value.code == Http.HOST_UNAVAILABLE
        assert control.controller == "human" and not control.may_act("owner", T0)
        if way == "kill fails":
            assert killed and not confirms
            typing.cancel()
            await asyncio.gather(typing, return_exceptions=True)
            confirms.append(None)
        await changed(state, control, takeover, "owner", machine)
        assert control.may_act("owner", datetime.now(UTC))
        store.close()

    asyncio.run(run())


def test_a_takeover_handed_back_early_ends_no_input_admitted_after(tmp_path):
    """The takeover is still ending input in the guest when the person hands back:
    the agent's next action waits for that to finish, so nothing kills it."""
    async def race():
        CALLER.set(None)
        ending, release = asyncio.Event(), asyncio.Event()
        typed = _Process(status=ExitStatus(0, None, False, False), ended=_ended())
        started = []

        class Runtime:
            async def exec(self, instance, spec):
                if spec.argv[-1] == INPUT:
                    ending.set()
                    await release.wait()
                    assert not started, "input began under a takeover still ending it"
                    return _finished(0)
                started.append(spec.argv)
                return typed

        state = SimpleNamespace(
            controls=Controls(), runtime=Runtime(), store=Store(tmp_path / "db")
        )
        machine = SimpleNamespace(id="m", instance_id="i")
        control = state.controls.of("m", "i")
        take = Desktop(action="takeover"), "owner", machine
        taking = asyncio.create_task(changed(state, control, *take))
        await ending.wait()
        await changed(state, control, Desktop(action="handback"), "owner", machine)
        free = unheld(state, machine)
        act = script(state, machine, "xdotool", "type", "x", admitted=free)
        typing = asyncio.create_task(act)
        await asyncio.sleep(0.05)
        release.set()
        await taking
        assert (await typing)[0] == 0 and control.controller == "agent"
        state.store.close()

    asyncio.run(race())
