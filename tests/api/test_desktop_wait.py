"""An agent waits for the person in one desktop status call, holding nothing."""

import asyncio
import json
import threading
import time
from contextlib import suppress
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from anyio.to_thread import current_default_thread_limiter as shared
from person import Person
from test_takeover_person import desk_of  # noqa: F401

from hostbox.api import desktop, files, wire
from hostbox.api.auth import CALLER
from hostbox.api.exec import Seats
from hostbox.api.mcp import serve
from hostbox.client.client import Client, HostboxError
from hostbox.desktop.control import LAPSE, Controls
from hostbox.mcp.server import remote
from hostbox.runtime.fake import SCREEN

SOON = 0.1


class Waiting(threading.Thread):
    def __init__(self, client: Client, seconds: int = 10):
        super().__init__(daemon=True)
        self.client, self.seconds, self.said = client, seconds, None
        self.began = time.monotonic()
        self.start()

    def run(self):
        try:
            self.said = self.client.desktop("t", {"waitSeconds": self.seconds})
        except HostboxError as error:
            self.said = {"code": error.code}
        self.ended = time.monotonic()

    def after(self, then: float) -> float:
        self.join(self.seconds + 5)
        assert self.said is not None, "the wait never answered"
        return self.ended - then


def waiting(desk, count=1):
    controls, end = desk.server.app.state.controls, time.monotonic() + 10
    while (control := controls[desk.machine["id"]]).waiting < count:
        assert time.monotonic() < end, f"{control.waiting} of {count} wait"
        time.sleep(0.005)
    return control


def asked(desk):
    said = desk.client.desktop("t", {"action": "request_human", "reason": "a passkey"})
    assert said["humanRequested"]["reason"] == "a passkey"


def test_a_wait_answers_within_100_ms_of_the_takeover_and_of_the_hand_back(desk):
    asked(desk)
    person = Person(desk.link)
    person.sign_in()
    waited = Waiting(desk.client)
    waiting(desk)
    began = time.monotonic()
    person.desktop("takeover")
    assert waited.after(began) < 1 and waited.said["controller"] == "human"
    assert waited.said["humanRequested"]["reason"] == "a passkey"
    waited = Waiting(desk.client)
    waiting(desk)
    person.desktop("handback")
    assert waited.after(time.monotonic()) < SOON, "the hand-back did not end the wait"
    assert (waited.said["controller"], waited.said["humanRequested"]) == ("agent", None)


def test_a_wait_answers_at_its_deadline_at_a_clear_and_after_that_at_once(desk):
    asked(desk)
    waited = Waiting(desk.client, seconds=1)
    assert 0.95 < waited.after(waited.began) < 1.5 and waited.said["humanRequested"]
    waited = Waiting(desk.client)
    waiting(desk)
    desk.client.desktop("t", {"action": "clear_request"})
    assert waited.after(time.monotonic()) < SOON
    assert waited.said["humanRequested"] is None
    began, said = time.monotonic(), desk.client.desktop("t", {"waitSeconds": 10})
    assert time.monotonic() - began < 1 and said["controller"] == "agent"


def test_a_wait_answers_within_100_ms_of_a_lapse(desk):
    person = Person(desk.link)
    person.sign_in()
    person.desktop("takeover")  # with no viewer open, it lapses 30 s after this
    controls = desk.server.app.state.controls
    taken, real = controls.clock(), controls.clock
    controls.clock = lambda: real() + LAPSE - timedelta(seconds=0.4)
    waited = Waiting(desk.client)
    lapses = time.monotonic() + (taken + LAPSE - controls.clock()).total_seconds()
    assert waited.after(lapses) < SOON and waited.ended > lapses - 0.05
    assert waited.said["controller"] == "agent"


def test_a_client_that_goes_away_frees_its_wait(desk):
    asked(desk)
    url = f"{desk.server.url}/v1/machines/t/desktop"
    with pytest.raises(httpx.ReadTimeout):  # still waiting at 0.5 s, it closes
        httpx.post(url, json={"waitSeconds": 60}, timeout=0.5,
                   headers={"Authorization": "Bearer hbo_t"})
    control, end = waiting(desk, 0), time.monotonic() + 1
    while control.waiting:
        assert time.monotonic() < end, "the wait outlived its client"
        time.sleep(0.01)


def test_a_wait_ends_with_the_screen_or_the_machine(desk, monkeypatch):
    asked(desk)
    waited = Waiting(desk.client)
    waiting(desk)
    desk.client.desktop("t", {"action": "stop"})
    assert waited.after(time.monotonic()) < SOON and not waited.said["running"]
    desk.client.desktop("t", {"action": "start"})
    asked(desk)
    monkeypatch.setattr(desktop, "POLL", 0.2)  # in place of its 5 s
    looks, look = [], desktop.screen
    monkeypatch.setattr(desktop, "screen", lambda *a: looks.append(a) or look(*a))
    many = [Waiting(Client(desk.server.url, "hbo_t")) for _ in range(5)]
    time.sleep(waiting(desk, 5) and 1)
    assert len(looks) <= 7, "each waiter asks the guest whether the screen runs"
    desk.memory.tmp.pop(SCREEN)  # the screen ends on its own
    ended = time.monotonic()
    assert max(each.after(ended) for each in many) < 0.5
    assert not any(each.said["running"] for each in many)
    desk.client.desktop("t", {"action": "start"})
    asked(desk)
    waited = Waiting(desk.client)
    waiting(desk)
    desk.client.settle(desk.client.act("t", "stop"), 30)
    assert waited.after(time.monotonic()) < 0.3
    assert waited.said == {"code": "machine_not_running"}


def test_many_wait_at_mcp_and_hold_no_worker_another_call_needs(desk):
    app, tokens = desk.server.app, [desk.client.create_token(
        {"name": f"w{n}", "scope": "all", "expiresInDays": 1}) for n in range(6)]
    app.state.mcp = remote
    app.add_api_route("/mcp", serve, methods=["POST"])

    @app.get("/lent")
    async def lent():
        return {"lent": shared().borrowed_tokens}

    def call(token, name, **arguments):
        body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments}}  # fmt: skip
        sent = {"Authorization": f"Bearer {token['token']}"}
        said = httpx.post(f"{desk.server.url}/mcp", json=body, headers=sent, timeout=30)
        return json.loads(said.json()["result"]["content"][0]["text"])

    asked(desk)
    said, waits = [], [threading.Thread(target=lambda t=t: said.append(call(
        t, "desktop_status", machine="t", wait_seconds=10))) for t in tokens[:5] * 8]
    [each.start() for each in waits]
    waiting(desk, desktop.WAITS)
    began, listed = time.monotonic(), call(tokens[5], "list_machines")
    assert listed and desk.client.desktop("t", {}) and time.monotonic() - began < 1
    assert desk.client.request("GET", "/lent") == {"lent": 0}  # of the shared pool
    desk.client.desktop("t", {"action": "clear_request"})
    cleared, _ = time.monotonic(), [each.join(5) for each in waits]
    assert time.monotonic() - cleared < 1
    seen = sorted(str(each.get("code", each.get("humanRequested"))) for each in said)
    assert seen == ["None"] * desktop.WAITS + ["concurrency_limit"] * 8


@pytest.mark.parametrize("body", [{"waitSeconds": 61}, {"waitSeconds": -1},
                                  {"action": "clear_request", "waitSeconds": 5}])
def test_a_wait_is_for_status_alone_and_60_seconds_at_most(desk, body):
    with pytest.raises(HostboxError, match="waitSeconds"):
        desk.client.desktop("t", body)


def a_wait_in_its_look(monkeypatch, disconnect=False):
    """waited() alone, its one look in the guest held until the test lets it go."""
    import asyncio
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from hostbox.api import wire
    from hostbox.desktop.control import Controls

    machine = SimpleNamespace(id="m", instance_id="i")
    state = SimpleNamespace(controls=Controls())
    control = state.controls.of(machine.id, machine.instance_id)
    control.asked = {"reason": "a passkey", "at": "now"}
    seats = []

    async def run():
        gone, inside, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def receive():
            await gone.wait()
            return {"type": "http.disconnect"}

        @asynccontextmanager
        async def seated(*_):
            seats.append(1)
            try:
                yield
            finally:
                seats.pop()

        async def screen(*_):
            inside.set()
            await release.wait()
            return (1280, 800)

        monkeypatch.setattr(desktop, "with_desktop", lambda *_: machine)
        monkeypatch.setattr(desktop, "seated", seated)
        monkeypatch.setattr(desktop, "screen", screen)
        monkeypatch.setattr(desktop, "POLL", 0.05)
        request = SimpleNamespace(app=SimpleNamespace(state=state), receive=receive)
        body = wire.Desktop(action="status", waitSeconds=15)
        waiter = asyncio.create_task(desktop.waited(request, "m", body, "owner"))
        await inside.wait()
        monkeypatch.setattr(desktop, "POLL", 2)  # a missed stir would sleep 2 s more
        if disconnect:
            gone.set()
        else:
            control.asked = None  # as clear_request does
            control.stir()
        began = asyncio.get_running_loop().time()
        if disconnect:
            await asyncio.sleep(0.2)
            seen = (waiter.done(), control.waiting, len(seats))
        else:
            release.set()
            await asyncio.wait_for(waiter, 10)
            seen = asyncio.get_running_loop().time() - began
        release.set()
        await asyncio.wait_for(waiter, 10)
        return seen

    return asyncio.run(run())


def test_a_change_during_the_look_in_the_guest_still_answers_at_once(monkeypatch):
    # Review: a clear that landed while the wait looked in the guest was missed,
    # and the wait slept a whole slice more.
    assert a_wait_in_its_look(monkeypatch) < 0.1


def test_a_caller_gone_during_the_look_in_the_guest_ends_the_wait(monkeypatch):
    # Review: the wait and its seat outlived a caller gone during the look.
    assert a_wait_in_its_look(monkeypatch, disconnect=True) == (True, 0, 0)


def test_a_clear_during_a_slow_look_in_the_guest_answers_at_once(monkeypatch):
    # Review: a slow look held the waiter 1.5 s past a clear that had ended.
    async def run():
        CALLER.set(None)
        machine = SimpleNamespace(id="m", instance_id="i")
        state = SimpleNamespace(controls=Controls(), seats=Seats())
        control = state.controls.of("m", "i")
        control.asked = {"reason": "test", "at": "now"}
        entered, disconnected = asyncio.Event(), asyncio.Event()
        count = 0

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def screen(*args):
            nonlocal count
            count += 1
            if count == 1:
                entered.set()
                await asyncio.sleep(1.5)
            return (1280, 800)

        def request(body):
            async def read():
                return body
            return SimpleNamespace(app=SimpleNamespace(state=state), receive=receive,
                                   body=read, scope={})

        monkeypatch.setattr(desktop, "with_desktop", lambda *_: machine)
        monkeypatch.setattr(desktop, "screen", screen)
        monkeypatch.setattr(desktop, "POLL", 0.01)
        monkeypatch.setattr(files, "touch", lambda *_: None)
        waiting = request(b'{"waitSeconds":10}')
        waiter = asyncio.create_task(desktop.desktop(waiting, "m"))
        await asyncio.wait_for(entered.wait(), 2)
        await desktop.desktop(request(b'{"action":"clear_request"}'), "m")
        began = time.monotonic()
        await waiter
        elapsed = time.monotonic() - began
        assert elapsed < 0.1, "a completed clear did not wake the waiter"
    asyncio.run(run())


def test_a_cancelled_wait_leaves_no_look_and_no_seat(monkeypatch):
    # Review: a wait cancelled during its look left the look and its seat.
    async def run():
        CALLER.set(None)
        machine = SimpleNamespace(id="m", instance_id="i")
        state = SimpleNamespace(controls=Controls(), seats=Seats())
        control = state.controls.of("m", "i")
        control.asked = {"reason": "test", "at": "now"}
        entered, release = asyncio.Event(), asyncio.Event()
        disconnected = asyncio.Event()

        async def receive():
            await disconnected.wait()
            return {"type": "http.disconnect"}

        async def screen(*args):
            entered.set()
            await release.wait()
            return (1280, 800)

        monkeypatch.setattr(desktop, "with_desktop", lambda *_: machine)
        monkeypatch.setattr(desktop, "screen", screen)
        monkeypatch.setattr(desktop, "POLL", 0.01)
        monkeypatch.setattr(files, "touch", lambda *_: None)
        request = SimpleNamespace(app=SimpleNamespace(state=state), receive=receive)
        body = wire.Desktop(waitSeconds=10)
        waiter = asyncio.create_task(desktop.waited(request, "m", body, "owner"))
        await asyncio.wait_for(entered.wait(), 2)
        waiter.cancel()
        with suppress(asyncio.CancelledError):
            await waiter
        await asyncio.sleep(0.05)
        orphaned = [
            t for t in asyncio.all_tasks() if t.get_coro().__name__ == "screen_ended"
        ]
        remaining = (control.waiting, state.seats.taken.total(), len(orphaned))
        release.set()
        await asyncio.gather(*orphaned)
        assert remaining == (0, 0, 0)
    asyncio.run(run())


def a_bare_wait(monkeypatch, read=0.05):
    """waited() and desktop() with stand-ins: a look in the guest takes `read` s."""
    CALLER.set(None)
    machine = SimpleNamespace(id="m", instance_id="i")
    state = SimpleNamespace(controls=Controls(), seats=Seats())
    control = state.controls.of("m", "i")
    control.asked = {"reason": "test", "at": "now"}
    looks = []

    async def receive():
        await asyncio.Event().wait()

    async def screen(*_):
        looks.append(1)
        await asyncio.sleep(read)
        return (1280, 800)

    def request(text):
        async def body():
            return text

        app = SimpleNamespace(state=state)
        return SimpleNamespace(app=app, receive=receive, body=body, scope={})

    monkeypatch.setattr(desktop, "with_desktop", lambda *_: machine)
    monkeypatch.setattr(desktop, "screen", screen)
    monkeypatch.setattr(files, "touch", lambda *_: None)
    return state, control, request, looks


def test_waits_woken_together_answer_without_a_look_each(monkeypatch):
    # Review: 32 woken waits each took a seat for a look of its own: 24 were
    # refused concurrency_limit.
    state, control, request, looks = a_bare_wait(monkeypatch)

    async def run():
        wait = b'{"waitSeconds":10}'
        waits = [desktop.desktop(request(wait), "m") for _ in range(32)]
        tasks = [asyncio.create_task(each) for each in waits]
        while control.waiting != 32:
            await asyncio.sleep(0.001)
        await desktop.desktop(request(b'{"action":"clear_request"}'), "m")
        return await asyncio.gather(*tasks, return_exceptions=True)

    answers = asyncio.run(run())
    assert all(json.loads(each.body)["humanRequested"] is None for each in answers)
    assert len(looks) <= 3, len(looks)


def test_a_slow_look_gives_way_to_a_lapse(monkeypatch):
    # Review: a lapse due in 0.15 s waited out a look of 1.5 s.
    state, control, request, _ = a_bare_wait(monkeypatch, read=1.5)
    control.take("person", state.controls.clock() - LAPSE + timedelta(seconds=0.15))

    async def run():
        # A look that succeeded just now answers, so only the wake is timed.
        control.size, control.sized = (1280, 800), asyncio.get_running_loop().time()
        began = asyncio.get_running_loop().time()
        body = wire.Desktop(waitSeconds=10)
        await desktop.waited(request(b""), "m", body, "owner")
        return asyncio.get_running_loop().time() - began

    assert asyncio.run(run()) < 0.6


def test_a_wait_cancelled_between_looks_leaves_no_task(monkeypatch):
    # Review: a wait cancelled while it slept left its watch on the event.
    state, control, request, _ = a_bare_wait(monkeypatch, read=0)

    async def run():
        body = wire.Desktop(waitSeconds=10)
        task = asyncio.create_task(desktop.waited(request(b""), "m", body, "owner"))
        await asyncio.sleep(0.05)  # past its first look, into its sleep
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.01)
        me = asyncio.current_task()
        return [t for t in asyncio.all_tasks() if t is not me and not t.done()]

    assert asyncio.run(run()) == []


def test_waits_woken_by_a_stop_answer_stopped_without_a_look(monkeypatch):
    # Review: a stop popped the control and 24 of 32 woken waits were refused.
    state, control, request, looks = a_bare_wait(monkeypatch)
    stopped = []

    async def script(*_):
        stopped.append(1)
        return 0, b""

    monkeypatch.setattr(desktop, "script", script)

    async def run():
        wait = b'{"waitSeconds":10}'
        waits = [desktop.desktop(request(wait), "m") for _ in range(32)]
        tasks = [asyncio.create_task(each) for each in waits]
        while control.waiting != 32 or control.size is None:
            await asyncio.sleep(0.001)
        await desktop.desktop(request(b'{"action":"stop"}'), "m")
        return await asyncio.gather(*tasks, return_exceptions=True)

    answers = asyncio.run(run())
    assert all(json.loads(each.body)["running"] is False for each in answers)
    assert stopped and len(looks) == 1, len(looks)


def test_a_look_that_fails_never_makes_an_old_size_new(monkeypatch):
    # Review: looks that failed renewed the size's age, so a wait answered with
    # a size 11 s old as if it were 1 s old.
    state, control, request, looks = a_bare_wait(monkeypatch, read=0)
    monkeypatch.setattr(desktop, "POLL", 0.05)

    async def failing(*_):
        looks.append(1)
        if len(looks) > 1:
            raise desktop.ApiError(desktop.Http.HOST_UNAVAILABLE, "guest unavailable")
        return (1280, 800)

    monkeypatch.setattr(desktop, "screen", failing)
    with pytest.raises(desktop.ApiError, match="guest unavailable"):
        asyncio.run(desktop.desktop(request(b'{"waitSeconds":1}'), "m"))
    assert len(looks) > 2


def a_held_look(monkeypatch):
    """A wait whose looks in the guest hold until `release` is set."""
    CALLER.set(None)
    machine = SimpleNamespace(id="m", instance_id="i")
    state = SimpleNamespace(controls=Controls(), seats=Seats())
    control = state.controls.of("m", "i")
    control.asked = {"reason": "test", "at": "now"}
    ev = SimpleNamespace(inside=asyncio.Event(), answering=asyncio.Event(),
                         release=asyncio.Event(), gone=asyncio.Event(),
                         stopped=False, looks=0)

    def lookup(*_):
        if ev.stopped:
            raise desktop.ApiError(desktop.Http.MACHINE_NOT_RUNNING, "machine stopped")
        return machine

    async def screen(*_):
        ev.looks += 1
        ev.inside.set()
        if ev.looks >= 2:
            ev.answering.set()
        await ev.release.wait()
        return (1280, 800)

    async def receive():
        await ev.gone.wait()
        return {"type": "http.disconnect"}

    async def script(*_):
        return 0, b""

    def request(text):
        async def body():
            return text

        app = SimpleNamespace(state=state)
        return SimpleNamespace(app=app, receive=receive, body=body, scope={})

    monkeypatch.setattr(desktop, "with_desktop", lookup)
    monkeypatch.setattr(desktop, "screen", screen)
    monkeypatch.setattr(desktop, "script", script)
    monkeypatch.setattr(files, "touch", lambda *_: None)
    return state, control, request, ev


def test_a_caller_gone_while_its_wait_answers_takes_its_look_and_seat(monkeypatch):
    # Review: a disconnect during the answer's look left the request and its seat.
    state, control, request, ev = a_held_look(monkeypatch)

    async def run():
        task = asyncio.create_task(desktop.desktop(request(b'{"waitSeconds":10}'), "m"))
        await ev.inside.wait()
        control.asked = None
        control.stir()
        await ev.answering.wait()
        ev.gone.set()
        await asyncio.sleep(0.2)
        return task.done(), control.waiting, control.readers, state.seats.taken.total()

    assert asyncio.run(run()) == (True, 0, 0, 0)


def test_a_machine_stopped_during_a_held_look_answers_within_a_slice(monkeypatch):
    # Review: a pending look kept the wait from seeing its machine stop.
    state, control, request, ev = a_held_look(monkeypatch)
    monkeypatch.setattr(desktop, "POLL", 0.1)

    async def run():
        task = asyncio.create_task(desktop.desktop(request(b'{"waitSeconds":10}'), "m"))
        await ev.inside.wait()
        ev.stopped = True
        await asyncio.sleep(0.3)
        done = task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return done, state.seats.taken.total()

    assert asyncio.run(run()) == (True, 0)


def test_a_stop_during_the_answers_look_stays_stopped(monkeypatch):
    # Review: the answer's look, ending after a stop, said running and made the
    # control again.
    state, control, request, ev = a_held_look(monkeypatch)

    async def run():
        task = asyncio.create_task(desktop.desktop(request(b'{"waitSeconds":10}'), "m"))
        await ev.inside.wait()
        control.asked = None
        control.stir()
        await ev.answering.wait()
        await desktop.desktop(request(b'{"action":"stop"}'), "m")
        ev.release.set()
        return json.loads((await task).body)["running"], "m" in state.controls

    assert asyncio.run(run()) == (False, False)


def test_a_caller_gone_during_an_answer_with_no_wait_ends_it(monkeypatch):
    # Review: with no person asked for, the answer's look kept a gone caller.
    state, control, request, ev = a_held_look(monkeypatch)
    control.asked = None

    async def run():
        task = asyncio.create_task(desktop.desktop(request(b'{"waitSeconds":10}'), "m"))
        await ev.inside.wait()
        ev.gone.set()
        await asyncio.sleep(0.2)
        return task.done(), control.readers, state.seats.taken.total()

    assert asyncio.run(run()) == (True, 0, 0)


def test_a_stop_during_the_answers_look_answers_at_once(monkeypatch):
    # Review: a stop during the answer's look was told only when the look ended.
    state, control, request, ev = a_held_look(monkeypatch)

    async def run():
        task = asyncio.create_task(desktop.desktop(request(b'{"waitSeconds":10}'), "m"))
        await ev.inside.wait()
        control.asked = None
        control.stir()
        await ev.answering.wait()
        await desktop.desktop(request(b'{"action":"stop"}'), "m")
        await asyncio.sleep(0.2)
        done = task.done()
        ev.release.set()
        running = json.loads((await task).body)["running"]
        return done, running, state.seats.taken.total()

    assert asyncio.run(run()) == (True, False, 0)


def test_a_machine_stopped_during_the_answers_look_answers_its_error(monkeypatch):
    # Review: the answer's look ignored the machine's stop and said running.
    state, control, request, ev = a_held_look(monkeypatch)
    monkeypatch.setattr(desktop, "POLL", 0.05)

    async def run():
        task = asyncio.create_task(desktop.desktop(request(b'{"waitSeconds":10}'), "m"))
        await ev.inside.wait()
        control.asked = None
        control.stir()
        await ev.answering.wait()
        ev.stopped = True
        await asyncio.sleep(0.3)
        done = task.done()
        ev.release.set()
        (answer,) = await asyncio.gather(task, return_exceptions=True)
        return done, getattr(answer, "code", answer), state.seats.taken.total()

    done, code, seats = asyncio.run(run())
    assert (done, code, seats) == (True, desktop.Http.MACHINE_NOT_RUNNING, 0)


def test_a_reader_after_the_last_one_left_gets_a_look_of_its_own(monkeypatch):
    # Review: a reader that joined a shared look as its last reader cancelled it
    # got CancelledError, not a status.
    state, control, request, looks = a_bare_wait(monkeypatch, read=0.05)
    machine = SimpleNamespace(id="m", instance_id="i")

    async def run():
        first = asyncio.create_task(desktop.shared_look(state, machine, control))
        await asyncio.sleep(0.01)
        first.cancel()
        second = asyncio.create_task(desktop.shared_look(state, machine, control))
        return await asyncio.gather(first, second, return_exceptions=True)

    first, second = asyncio.run(run())
    assert isinstance(first, asyncio.CancelledError)
    assert second == (1280, 800) and len(looks) == 2


def test_a_viewer_waits_for_the_desktop_to_differ_from_what_it_saw(desk):
    """The viewer page's wait: in any state, until the object it last read moves."""
    person = Person(desk.link)
    path = f"/v1/machines/{person.machine}/desktop"
    person.sign_in()
    seen = person.desktop("status")
    keep = {k: seen[k] for k in ("running", "controller", "controllerSince", "yours",
                                 "humanRequested")}  # fmt: skip

    def viewer(seconds=10, seen=keep):
        said = SimpleNamespace(began=time.monotonic())
        body = {"waitSeconds": seconds, "seen": seen}
        go = lambda: setattr(said, "said", person.ask("POST", path, body))  # noqa: E731
        said.thread = threading.Thread(target=go, daemon=True)
        said.thread.start()
        return said

    def after(said, then):
        said.thread.join(15)
        assert said.said[0] == 200, said.said
        return time.monotonic() - then, said.said[1]

    waited = viewer(seconds=1)  # the agent holds it and asks for no one: it waits
    took, said = after(waited, waited.began)
    assert 0.95 < took < 1.5 and said["controller"] == "agent"
    waited = viewer()
    waiting(desk)
    began = time.monotonic()
    asked(desk)
    took, said = after(waited, began)
    assert took < SOON and said["humanRequested"]["reason"] == "a passkey"
    waited = viewer()  # what it saw is already old: it answers at once
    took, said = after(waited, waited.began)
    assert took < 1 and said["humanRequested"]
    seen = {**keep, "humanRequested": said["humanRequested"]}
    waited = viewer(seen=seen)
    waiting(desk)
    began = time.monotonic()
    desk.client.desktop("t", {"action": "status"})
    assert waited.thread.is_alive(), "a read that moved nothing does not end it"
    person.desktop("takeover")
    took, said = after(waited, began)
    assert took < SOON and said["yours"] and said["controller"] == "human"
    status, refused = person.ask("POST", path, {"seen": keep})
    assert status == 400 and "seen" in refused["error"]["message"]
