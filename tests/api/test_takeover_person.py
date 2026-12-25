"""The takeover journey's person against a real hostboxd on the fake runtime: the watch
link signs in, the relay draws a frame, and only the control connection's keys and
clicks reach the guest's screen."""

import logging
import struct
import time
from dataclasses import replace
from functools import partial

import pytest
from person import Person
from test_exec_contract import Rig, listening, served

from hostbox.api.denial import Denying
from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.fake import PRESSED, FakeRuntime


@pytest.fixture(name="desk")
def desk_of(fake):
    return desk(fake)


def desk(fake):
    state = fake.server.app.state
    state.templates = desktop = [replace(state.templates[0], desktop=True)]

    async def templates():
        return desktop

    fake.runtime.list_templates = templates
    fake.client.desktop("t", {"action": "start"})
    made = fake.client.create_token({"name": "a", "scope": "all", "expiresInDays": 1})
    agent = Client(fake.server.url, made["token"])
    fake.link = agent.request("POST", "/v1/machines/t/desktop/view")["url"]
    fake.memory = next(iter(fake.runtime._host.instances.values())).memory
    return fake


def heard(memory, after) -> bytes:
    after.quiet(0.3)  # the relay has passed on what was sent before
    return memory.tmp.pop(PRESSED, b"")


def test_a_person_signs_in_with_the_link_watches_takes_control_and_hands_back(desk):
    person = Person(desk.link)
    person.sign_in()
    watch = person.screen(view_only=True)
    watch.first()
    assert (watch.width, watch.height) == (1280, 800)
    watch.key(ord("v"))
    assert heard(desk.memory, watch) == b""
    assert person.desktop("takeover")["yours"]
    hand = person.screen(view_only=False)
    hand.first()
    hand.key(ord("q"))
    hand.click(10, 20)
    pressed = struct.pack(">BBxxIBBxxI", 4, 1, ord("q"), 4, 0, ord("q"))
    assert heard(desk.memory, hand) == pressed + struct.pack(">BBHH", 5, 0, 10, 20) + \
        struct.pack(">BBHH", 5, 1, 10, 20) + struct.pack(">BBHH", 5, 0, 10, 20)
    assert person.desktop("handback")["controller"] == "agent"
    hand.key(ord("z"))
    assert heard(desk.memory, hand) == b""
    status, said = person.ask("POST", "/v1/machines/t/desktop", {"action": "stop"})
    assert status == 403, said


def test_a_viewer_that_goes_away_writes_nothing_at_error(store, caplog):
    """A tab closed sends a close frame, and a lost network none: either way the
    relay ends, and hostboxd, with the WebSocket protocol it runs, logs no error."""
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    made = partial(served, store, runtime, "sha256:b")
    with listening(made, ws=Denying, log_config=None, log_level=None) as server:
        rig = desk(Rig(server, runtime, store))
        person = Person(rig.link)
        person.sign_in()
        for closes in (True, False):
            watch = person.screen(view_only=True)
            watch.first()
            if closes:
                watch.send(b"\x03\xe8", 8)
            watch.close()
            gone(server)
        errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert errors == []


def gone(server, seconds=5):
    controls, end = server.app.state.controls, time.monotonic() + seconds
    while any(c.viewers.total() for c in controls.values()):
        assert time.monotonic() < end, "the relay did not end"
        time.sleep(0.01)
