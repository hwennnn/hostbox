import asyncio
import struct
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from hostbox.client.client import HostboxError
from hostbox.runtime.fake import HEARD, PAINTED

UPDATE = struct.pack(">BBHHHH", 3, 1, 0, 0, 1280, 800)
INPUT = struct.pack(">BBxxIBBHH", 4, 1, 0x61, 5, 1, 10, 20) + b"\6\0\0\0\0\0\0\2hi"
SENT = b"RFB 003.008\n\x01\x00" + UPDATE + INPUT + UPDATE
VIEWER, PORT = "hostbox-vnc.v1", "hostbox-port.v1"


@pytest.fixture
def screen(fake):
    state = fake.server.app.state
    state.templates = desktop = [replace(state.templates[0], desktop=True)]

    async def templates():
        return desktop

    fake.runtime.list_templates = templates
    fake.client.desktop("t", {"action": "start"})
    return fake


def ticket(rig, machine="t", **body) -> dict:
    body = {"purpose": "vnc", **body}
    return rig.client.request("POST", f"/v1/machines/{machine}/access", body=body)


def heard(rig) -> bytes:
    with rig.store.transaction() as tx:
        instance = tx.machine(rig.machine["id"]).instance_id
    return rig.runtime._host.instances[instance].memory.tmp.pop(HEARD, b"")


async def viewed(rig, url, value, chunks=(SENT,), protocol=VIEWER) -> bytes:
    address, dial = rig.client.socket(url)
    offered = [protocol, f"hostbox-ticket.{value}"]
    async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
        assert ws.subprotocol == protocol
        greeting = await ws.recv()
        for chunk in chunks:
            await ws.send(chunk)
        await asyncio.sleep(0.2)
    return greeting


def refused(rig, url: str, value: str, protocol=VIEWER) -> int:
    with pytest.raises(InvalidStatus) as no:
        asyncio.run(viewed(rig, url, value, protocol=protocol))
    return no.value.response.status_code


def test_a_view_only_viewer_sees_the_screen_and_its_input_is_dropped(screen):
    asked = ticket(screen)
    assert asked["url"] == f"/v1/machines/{screen.machine['id']}/vnc"
    assert set(asked) == {"ticket", "expiresAt", "url"}
    split = [SENT[i : i + 5] for i in range(0, len(SENT), 5)]
    assert asyncio.run(viewed(screen, asked["url"], asked["ticket"], split)) == (
        b"RFB 003.008\n")
    assert heard(screen) == b"RFB 003.008\n\x01\x01" + UPDATE + UPDATE


def test_a_ticket_works_once_for_its_machine_until_it_expires(screen):
    first = ticket(screen)
    asyncio.run(viewed(screen, first["url"], first["ticket"]))
    assert refused(screen, first["url"], first["ticket"]) == 401
    port, vnc = screen.client.access("t", 8000)["ticket"], ticket(screen)["ticket"]
    assert refused(screen, first["url"], port) == 401
    assert refused(screen, "/v1/machines/t/ports/8000", vnc, PORT) == 401
    other = screen.client.settle(screen.client.create({"name": "u"}), 60)
    late = ticket(screen)["ticket"]
    assert refused(screen, f"/v1/machines/{other['id']}/vnc", late) == 401
    stale = ticket(screen)
    tickets = screen.server.app.state.tickets
    machine, target, _, *rest = tickets[stale["ticket"]]
    tickets[stale["ticket"]] = (machine, target, datetime.now(UTC), *rest)
    assert refused(screen, stale["url"], stale["ticket"]) == 401


def test_a_control_ticket_sends_input_only_while_its_session_holds_control(screen):
    def sent(**body):
        asked = ticket(screen, **body)
        asyncio.run(viewed(screen, asked["url"], asked["ticket"]))
        return INPUT in heard(screen)

    assert not sent(viewOnly=False)
    screen.client.desktop("t", {"action": "takeover"})
    assert not sent()
    assert sent(viewOnly=False)
    screen.client.desktop("t", {"action": "handback"})
    assert not sent(viewOnly=False)


def test_an_open_viewer_keeps_control_and_a_closed_one_lapses(screen):
    controls, at = screen.server.app.state.controls, [datetime.now(UTC)]
    controls.clock = lambda: at[0]
    asked, _ = ticket(screen), screen.client.desktop("t", {"action": "takeover"})

    async def watched_for_a_minute():
        address, dial = screen.client.socket(asked["url"])
        offered = [VIEWER, f"hostbox-ticket.{asked['ticket']}"]
        async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
            await ws.recv()
            at[0] += timedelta(seconds=60)
            return screen.client.desktop("t", {})

    seen = asyncio.run(watched_for_a_minute())
    assert (seen["controller"], seen["viewers"]) == ("human", 1)
    while screen.client.desktop("t", {})["viewers"]:
        pass
    at[0] += timedelta(seconds=29)
    assert screen.client.desktop("t", {})["controller"] == "human"
    at[0] += timedelta(seconds=2)
    back = screen.client.desktop("t", {})
    assert (back["controller"], back["viewers"]) == ("agent", 0)


def test_a_viewer_needs_a_desktop_that_runs(screen):
    asked = ticket(screen)
    screen.client.desktop("t", {"action": "stop"})
    assert refused(screen, asked["url"], asked["ticket"]) == 409
    screen.client.settle(screen.client.create({"name": "plain"}), 60)
    state = screen.server.app.state
    state.templates = [replace(state.templates[0], id="other")]
    for body, code in (({}, "unsupported_on_runtime"), ({"port": 1}, "unknown_field")):
        with pytest.raises(HostboxError) as no:
            ticket(screen, "plain" if not body else "t", **body)
        assert no.value.code == code


def test_an_open_viewer_is_activity(screen):
    def last():
        with screen.store.transaction() as tx:
            return tx.machine(screen.machine["id"]).last_activity_at

    before, asked = last(), ticket(screen)
    asyncio.run(viewed(screen, asked["url"], asked["ticket"]))
    assert last() > before


def test_the_fake_screen_answers_a_viewer_as_xvnc_does_with_one_colour(screen):
    given, whole = ticket(screen), 16 + 1280 * 800 * 4

    async def watched():
        address, dial = screen.client.socket(given["url"])
        offered = [VIEWER, f"hostbox-ticket.{given['ticket']}"]
        async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
            said = [await ws.recv()]
            for sent in (b"RFB 003.008\n", b"\1", b"\1"):
                await ws.send(sent)
                said.append(await ws.recv())
            await ws.send(struct.pack(">BBHHHH", 3, 0, 0, 0, 1280, 800))
            while len(frame := b"".join(said[4:])) < whole:
                said.append(await ws.recv())
        return said[:4], frame

    said, frame = asyncio.run(watched())
    assert said[1:3] == [b"\1\1", b"\0\0\0\0"]
    assert said[3][:4] == struct.pack(">HH", 1280, 800) and said[3].endswith(b"hostbox")
    assert frame[:16] == struct.pack(">BxHHHHHi", 0, 1, 0, 0, 1280, 800, 0)
    assert len(frame) == whole and frame[16:24] == PAINTED * 2
