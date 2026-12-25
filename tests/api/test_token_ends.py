import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace

import httpx
import pytest
from test_agent_tokens import mint, said

from hostbox.api import exec as exec_route
from hostbox.api import files
from hostbox.api.errors import ApiError, Http
from hostbox.api.files import CHUNK
from hostbox.client.client import HostboxError
from hostbox.domain import types as t
from hostbox.runtime.fake import COUNTER

GONE = (401, "invalid_key")
HELD = {"cmd": COUNTER, "timeoutSeconds": 8}


def now():
    return datetime.now(UTC)


def revoke(rig, name="a"):
    with rig.store.transaction() as tx:
        tx.revoke_token(f"tok_{name}", now())


def follow(client, opened):
    """What a stream sent, and whether it closed inside three seconds."""
    deadline, sent = monotonic() + 3, []
    with client._http.stream("GET", "/v1/events/stream") as response:
        assert response.status_code == 200
        opened.set()
        for line in response.iter_lines():
            sent.append(line)
            if monotonic() > deadline:
                return sent, False
    return sent, True


def probe(rig):
    with rig.store.transaction() as tx:
        tx.append_event(now(), "probe", {})


@pytest.mark.parametrize("scope", [t.TokenScope.ALL, t.TokenScope.OWN])
def test_a_revoked_token_gets_nothing_more_on_an_open_stream(fake, scope):
    client, other = mint(fake, "a", scope), mint(fake, "b", t.TokenScope.ALL)
    opened = Event()
    start = other.wait_events(None, None, 0)["last"]
    with ThreadPoolExecutor(2) as pool:
        following = pool.submit(follow, client, opened)
        kept = pool.submit(other.wait_events, start, None, 2)
        assert opened.wait(5)
        sleep(0.2)
        revoke(fake)
        probe(fake)
        sent, closed = following.result()
    assert closed and "event: probe" not in sent
    assert [e["kind"] for e in kept.result()["events"]] == ["probe"]


def test_a_stream_closes_at_its_token_expiry(fake):
    client = mint(fake, "a", t.TokenScope.ALL, expires=now() + timedelta(seconds=0.5))
    opened = Event()
    with ThreadPoolExecutor(1) as pool:
        following = pool.submit(follow, client, opened)
        assert opened.wait(5)
        sleep(0.7)
        probe(fake)
        sent, closed = following.result()
    assert closed and "event: probe" not in sent


def counting(rig):
    deadline = monotonic() + 10
    while not rig.counted():
        assert monotonic() < deadline


def test_a_streamed_command_dies_with_its_token(rig):
    client = mint(rig, "a", t.TokenScope.ALL)
    id = rig.machine["id"]
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(lambda: list(client.exec_events(id, HELD)))
        counting(rig)
        revoke(rig)
        with pytest.raises(HostboxError) as ended:
            running.result(5)
    assert ended.value.code == "invalid_key"
    rig.assert_counter_stopped()


def test_a_waited_command_dies_with_its_token_and_answers_nothing(rig):
    client = mint(rig, "a", t.TokenScope.ALL)
    id = rig.machine["id"]
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(client.exec, id, HELD)
        counting(rig)
        revoke(rig)
        with pytest.raises(HostboxError) as ended:
            running.result(5)
    assert (ended.value.status, ended.value.code) == GONE
    rig.assert_counter_stopped()


class Hangs:
    """A read that sends all but its last byte, then waits to be killed."""

    def __init__(self, handle):
        self.handle, self.killed = handle, asyncio.Event()

    async def output(self):
        async for stream, data in self.handle.output():
            yield stream, data[:-1]
        await self.killed.wait()

    async def kill(self):
        self.killed.set()
        await self.handle.kill()

    async def wait(self):
        await self.killed.wait()
        return await self.handle.wait()


def test_a_file_read_breaks_when_its_token_ends(fake):
    base = f"/v1/machines/{fake.machine['id']}/files"
    put = fake.http.put(base, params={"path": "/data/home/x"}, content=b"hello")
    assert put.status_code == 201
    real = fake.runtime.exec

    async def exec(instance_id, spec):
        handle = await real(instance_id, spec)
        return Hangs(handle) if "read" in spec.argv else handle

    fake.runtime.exec = exec
    client = mint(fake, "a", t.TokenScope.ALL)

    def read():
        asked = {"params": {"path": "/data/home/x"}, "timeout": 5}
        with client._http.stream("GET", f"{base}/content", **asked) as response:
            assert response.status_code == 200
            return response.read()

    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(read)
        sleep(0.3)
        revoke(fake)
        with pytest.raises(httpx.RemoteProtocolError):
            reading.result(6)
    deadline = monotonic() + 5
    while fake.seats.taken:
        assert monotonic() < deadline
        sleep(0.02)


class SaysNothing(Hangs):
    async def output(self):
        await self.killed.wait()
        return
        yield


def test_a_read_that_never_opens_ends_with_its_token(fake):
    base = f"/v1/machines/{fake.machine['id']}/files"
    real, held = fake.runtime.exec, []

    async def exec(instance_id, spec):
        handle = await real(instance_id, spec)
        if "read" in spec.argv:
            held.append(SaysNothing(handle))
            return held[0]
        return handle

    fake.runtime.exec = exec
    client = mint(fake, "a", t.TokenScope.ALL)
    asked = {"params": {"path": "/data/home/x"}, "timeout": 5}
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(client._http.get, f"{base}/content", **asked)
        while not held:
            sleep(0.02)
        revoke(fake)
        assert said(reading.result(3)) == GONE
    assert held[0].killed.is_set()


class OneEndMarker:
    """Docker and Firecracker hand out one end marker, to the first reader in line."""

    def __init__(self):
        self.line = []

    async def output(self):
        self.line.append(asyncio.get_running_loop().create_future())
        await self.line[-1]
        return
        yield

    async def kill(self):
        await asyncio.sleep(0)
        next(reader for reader in self.line if not reader.done()).set_result(None)


def test_the_reader_goes_before_the_cleanup_starts(monkeypatch):
    async def ended_at_once(store, id):
        await asyncio.sleep(0)

    async def reads(handle):
        async for _ in handle.output():
            pass

    async def run():
        handle = OneEndMarker()
        state = SimpleNamespace(store=None)
        opened = exec_route.before_the_token_ends(state, reads(handle), handle)
        await asyncio.wait_for(opened, 1)

    monkeypatch.setattr(exec_route, "token_ended", ended_at_once)
    monkeypatch.setattr(exec_route, "caller_id", lambda: None)
    with pytest.raises(ApiError) as ended:
        asyncio.run(run())
    assert ended.value.code is Http.INVALID_KEY


def test_a_listing_that_hangs_ends_with_its_token(fake):
    base = f"/v1/machines/{fake.machine['id']}/files"
    real, held = fake.runtime.exec, []

    async def exec(instance_id, spec):
        handle = await real(instance_id, spec)
        if "look" in spec.argv:
            held.append(SaysNothing(handle))
            return held[0]
        return handle

    fake.runtime.exec = exec
    client = mint(fake, "a", t.TokenScope.ALL)
    asked = {"params": {"path": "/data/home"}, "timeout": 5}
    with ThreadPoolExecutor(1) as pool:
        reading = pool.submit(client._http.get, base, **asked)
        while not held:
            sleep(0.02)
        revoke(fake)
        assert said(reading.result(3)) == GONE
    assert held[0].killed.is_set()


def test_an_upload_stops_at_the_next_chunk_after_its_token_ends(fake, monkeypatch):
    base = f"/v1/machines/{fake.machine['id']}/files"
    client = mint(fake, "a", t.TokenScope.ALL)
    real, asked_of_guest = files.asked_of_guest, []

    def noted(state, machine, path, *args, **more):
        asked_of_guest.append(args[0])
        return real(state, machine, path, *args, **more)

    monkeypatch.setattr(files, "asked_of_guest", noted)

    def body():
        yield b"x"
        sleep(0.3)
        revoke(fake)
        yield b"x" * CHUNK

    asked = {"params": {"path": "/data/home/up"}, "content": body()}
    assert said(client._http.put(base, **asked)) == GONE
    entries = fake.http.get(base, params={"path": "/data/home"}).json()["entries"]
    assert not [e for e in entries if e["path"].rsplit("/")[-1].endswith("up")]
    assert "append" not in asked_of_guest


def test_a_read_that_outlives_its_token_answers_nothing(fake, monkeypatch):
    base = f"/v1/machines/{fake.machine['id']}/files"
    put = fake.http.put(base, params={"path": "/data/home/x"}, content=b"secret")
    assert put.status_code == 201
    client = mint(fake, "a", t.TokenScope.ALL)
    real = files.asked_of_guest

    async def revoked_meanwhile(*args, **more):
        answer = await real(*args, **more)
        revoke(fake)
        return answer

    monkeypatch.setattr(files, "asked_of_guest", revoked_meanwhile)
    answer = client._http.get(base, params={"path": "/data/home/x"})
    assert said(answer) == GONE
    assert b"secret" not in answer.content


def test_a_finished_command_answers_nothing_once_its_token_ended(fake):
    client = mint(fake, "a", t.TokenScope.ALL)
    real = fake.runtime.exec

    async def revoked_meanwhile(instance_id, spec):
        handle = await real(instance_id, spec)
        revoke(fake)
        return handle

    fake.runtime.exec = revoked_meanwhile
    with pytest.raises(HostboxError) as ended:
        client.exec(fake.machine["id"], {"cmd": "echo private"})
    assert ended.value.code == "invalid_key"


def test_a_wait_on_an_operation_ends_with_its_token(fake):
    for n in range(4):
        fake.client.settle(fake.client.create({"name": f"m{n}"}))
    client = mint(fake, "a", t.TokenScope.ALL)
    id = client.create({"name": "queued"})["id"]
    while client.request("GET", f"/v1/operations/{id}")["phase"] != "waiting_for_slot":
        sleep(0.01)  # a wait that began before the op parked ends at its move
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(client._http.get, f"/v1/operations/{id}?wait=3s")
        sleep(0.3)
        revoke(fake)
        assert said(waiting.result()) == GONE
