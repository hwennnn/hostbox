"""A slow sync of the database costs the answer that waits for it, never every
request: /healthz and a read still answer while one is held, and a retry of the
held create, which reports it, waits for it too."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from time import sleep

import httpx
import pytest
from starlette.requests import Request
from test_exec_contract import listening, served

from hostbox import durable
from hostbox.api.auth import CALLER
from hostbox.api.routes import create_machine, refresh_templates
from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import MachineState
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

AUTH = {"Authorization": "Bearer hbo_t"}


class HeldDisk(Store):
    def __init__(self, path):
        super().__init__(path)
        self.held, self.reached = threading.Event(), threading.Event()
        self.held.set()

    def _fsync_wal(self) -> None:
        self.reached.set()
        assert self.held.wait(30)
        super()._fsync_wal()


def test_a_held_sync_stalls_only_the_answer_that_waits_for_it(tmp_path):
    store = HeldDisk(tmp_path / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        web = httpx.Client(base_url=server.url, headers=AUTH, timeout=30)
        assert web.get("/v1/machines").status_code == 200
        store.held.clear()
        store.reached.clear()
        with ThreadPoolExecutor(2) as pool:
            key, body = {"Idempotency-Key": "held"}, {"name": "h"}
            create = pool.submit(web.post, "/v1/machines", json=body, headers=key)
            assert store.reached.wait(10)
            fast = httpx.Client(base_url=server.url, headers=AUTH, timeout=2)
            assert fast.get("/healthz").status_code == 200
            listed = fast.get("/v1/machines").json()["machines"]
            assert [m["name"] for m in listed] == ["h"]
            retry = pool.submit(web.post, "/v1/machines", json=body, headers=key)
            with pytest.raises(TimeoutError):
                retry.result(timeout=1)
            assert not create.done()
            store.held.set()
            assert create.result().status_code == 202
            assert retry.result().json() == create.result().json()
    store.close()


def test_an_agents_read_does_not_wait_and_a_held_answer_still_ends_with_its_token(
    tmp_path,
):
    """Noting when a token was last used is no promise to its request. And an
    answer that waited for the disk is still refused if its token ended meanwhile."""
    store = HeldDisk(tmp_path / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        owner = httpx.Client(base_url=server.url, headers=AUTH, timeout=30)
        made = owner.post("/v1/admin/tokens", json={"name": "a", "scope": "all"}).json()
        agent = {"Authorization": f"Bearer {made['token']}"}
        store.held.clear()
        store.reached.clear()
        fast = httpx.Client(base_url=server.url, headers=agent, timeout=2)
        assert fast.get("/v1/machines").status_code == 200  # Its first use, noted.
        with ThreadPoolExecutor(2) as pool:
            slow = httpx.Client(base_url=server.url, headers=agent, timeout=30)
            key, body = {"Idempotency-Key": "held"}, {"name": "h"}
            create = pool.submit(slow.post, "/v1/machines", json=body, headers=key)
            assert store.reached.wait(10), create.result(1).text
            revoke = pool.submit(owner.delete, f"/v1/admin/tokens/{made['id']}")
            with pytest.raises(TimeoutError):
                revoke.result(timeout=1)
            assert not create.done()
            store.held.set()
            assert revoke.result().status_code == 200
            assert create.result().status_code == 401
    store.close()


class HeldWrite(Store):
    """Holds the next commit that wrote on the durable connection, inside SQLite's
    write lock and the store's, as a write stuck on the disk would."""

    def __init__(self, path):
        super().__init__(path)
        self.held, self.reached = threading.Event(), threading.Event()
        self.held.set()

    @contextmanager
    def _atomically(self, conn):
        with super()._atomically(conn) as tx:
            before = conn.total_changes
            yield tx
            if conn is self._conn and conn.total_changes > before:
                self.reached.set()
                assert self.held.wait(30)


def test_a_held_write_stalls_only_the_answer_that_waits_for_it(tmp_path):
    store = HeldWrite(tmp_path / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        owner = httpx.Client(base_url=server.url, headers=AUTH, timeout=30)
        made = owner.post("/v1/admin/tokens", json={"name": "a", "scope": "all"}).json()
        agent = {"Authorization": f"Bearer {made['token']}"}
        fast = httpx.Client(base_url=server.url, headers=agent, timeout=2)
        store.held.clear()
        store.reached.clear()
        with ThreadPoolExecutor(2) as pool:
            key, body = {"Idempotency-Key": "held"}, {"name": "h"}
            create = pool.submit(owner.post, "/v1/machines", json=body, headers=key)
            assert store.reached.wait(10), create.result(1).text
            assert fast.get("/healthz").status_code == 200
            # The token's first use: noting it waits behind the held write, not this.
            assert fast.get("/v1/machines").json()["machines"] == []
            retry = pool.submit(owner.post, "/v1/machines", json=body, headers=key)
            with pytest.raises(TimeoutError):
                retry.result(timeout=1)
            assert not create.done()
            store.held.set()
            assert create.result().status_code == 202
            assert retry.result().json() == create.result().json()
            listed = fast.get("/v1/machines").json()["machines"]
            assert [m["name"] for m in listed] == ["h"]
    store.close()


def posted(app, key: str) -> Request:
    headers = [(b"idempotency-key", key.encode())]
    scope = {"type": "http", "method": "POST", "path": "/v1/machines", "app": app}
    request = Request(scope | {"headers": headers})
    request._body = b'{"name": "m"}'
    return request


def rig(tmp_path):
    CALLER.set(None)
    store = HeldWrite(tmp_path / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    return store, served(store, runtime, "sha256:b", port=0)


async def states(store, app) -> list[MachineState]:
    await app.state.converger.settle()
    with store.read() as tx:
        return [m.state for m in tx.machines()]


def test_a_create_that_commits_after_its_caller_left_is_still_driven(tmp_path):
    async def main():
        store, app = rig(tmp_path)
        await refresh_templates(app.state)
        store.held.clear()
        create = asyncio.create_task(create_machine(posted(app, "left")))
        assert await asyncio.to_thread(store.reached.wait, 10)
        create.cancel()
        with pytest.raises(asyncio.CancelledError):
            await create
        store.held.set()
        await store.write(lambda tx: None)
        assert await states(store, app) == [MachineState.RUNNING]
        store.close()

    asyncio.run(main())


def test_a_replay_drives_a_queued_operation_nothing_drives(tmp_path):
    async def main():
        store, app = rig(tmp_path)
        await refresh_templates(app.state)
        app.state.converger.kick = lambda _: None
        first = await create_machine(posted(app, "again"))
        assert await states(store, app) == [MachineState.CREATING]
        del app.state.converger.kick
        again = await create_machine(posted(app, "again"))
        assert again.body == first.body
        assert await states(store, app) == [MachineState.RUNNING]
        store.close()

    asyncio.run(main())


def test_a_machine_that_moves_on_beside_a_held_write_stalls_no_answer(tmp_path):
    """One machine's converger commits while another create's write is held."""
    store, made = HeldWrite(tmp_path / "db"), threading.Event()
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    ensure_disk, paused = runtime.ensure_disk, threading.Event()

    async def held_disk(*args):
        paused.set()
        while not made.is_set():
            await asyncio.sleep(0.005)
        return await ensure_disk(*args)

    runtime.ensure_disk = held_disk
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        owner = Client(server.url, "hbo_t")
        made_token = owner.create_token({"name": "a", "scope": "all"})
        agent = Client(server.url, made_token["token"])
        agent._http.timeout = httpx.Timeout(2)
        first = owner.create({"name": "first"})
        assert paused.wait(10)
        store.held.clear()
        store.reached.clear()
        with ThreadPoolExecutor(1) as pool:
            create = pool.submit(owner.create, {"name": "held"})
            assert store.reached.wait(10)
            made.set()
            sleep(0.2)
            assert agent.healthz()["status"] == "ok"
            assert [m["name"] for m in agent.machines()] == ["first"]
            store.held.set()
            assert owner.settle(create.result(), 10)["state"] == "running"
        assert owner.settle(first, 10)["state"] == "running"
    store.close()


def test_a_held_runtime_state_write_stalls_no_answer(tmp_path, monkeypatch):
    """The fake runtime keeps its host in a file it syncs after each step, as the
    Firecracker runtime keeps its records: a write stuck on the disk holds the
    machine's next step, never the create's answer, /healthz, or a read."""
    store, held, reached = Store(tmp_path / "db"), threading.Event(), threading.Event()
    held.set()
    write = durable.write

    def held_write(path, data, mode=0o600):
        reached.set()
        assert held.wait(30)
        write(path, data, mode)

    monkeypatch.setattr(durable, "write", held_write)
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, state_dir=tmp_path / "fake")
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        owner = Client(server.url, "hbo_t")
        fast = httpx.Client(base_url=server.url, headers=AUTH, timeout=2)
        held.clear()
        reached.clear()
        with ThreadPoolExecutor(1) as pool:
            create = pool.submit(owner.create, {"name": "h"})
            assert reached.wait(10)
            assert fast.get("/healthz").status_code == 200
            listed = fast.get("/v1/machines").json()["machines"]
            assert [m["name"] for m in listed] == ["h"]
            operation = create.result(timeout=2)
            path = f"/v1/operations/{operation['id']}"
            assert fast.get(path).json()["state"] != "succeeded"
            held.set()
            assert owner.settle(operation, 10)["state"] == "running"
    store.close()


class Taken:
    """The store's write lock, noting each thread that takes it."""

    def __init__(self, lock):
        self.lock, self.by = lock, set()

    def __enter__(self):
        self.by.add(threading.get_ident())
        return self.lock.__enter__()

    def __exit__(self, *raised):
        return self.lock.__exit__(*raised)


def test_the_event_loop_never_takes_the_write_lock_while_serving(tmp_path):
    store = Store(tmp_path / "db")
    caps = Capabilities(True, True, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    destroy = runtime.destroy_instance

    async def slow_stop(*args):
        await asyncio.sleep(0.3)
        return await destroy(*args)

    runtime.destroy_instance = slow_stop
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        store._lock = taken = Taken(store._lock)
        owner = Client(server.url, "hbo_t")
        made = owner.create_token({"name": "a", "scope": "all"})
        agent = Client(server.url, made["token"])
        machine = agent.settle(agent.create({"name": "w"}))["id"]
        assert agent.exec(machine, {"argv": ["true"]})["exitCode"] == 0
        agent.write_file(machine, "/data/home/f", b"x")
        agent.hold_lease(machine, "l", 60)
        agent.release_lease(machine, "l")
        owner.settle(owner.act(machine, "suspend"))
        owner.settle(owner.act(machine, "resume"))
        assert owner.reap()["reaper"]["staleWrites"] == 0
        owner.revoke_token(made["id"], stop=True)
        # The revoke answers once its stops are queued, not once they end.
        (stop,) = [o for o in owner.operations(machine) if o["type"] == "stop"]
        assert owner.settle(stop, 10)["state"] == "stopped"
        owner.settle(owner.save_snapshot(machine, "s"))
        for operation in owner.fork(machine, "c")["operations"]:
            owner.settle(operation)
        owner.delete_snapshot("s", "s")
        owner.settle(owner.delete("c-1", "c-1"))
        owner.settle(owner.delete(machine, "w"))
        asyncio.run(runtime.ensure_disk("m_orphan", 1, None))
        assert owner.gc(disks=True)["removed"]["disks"] == ["m_orphan"]
        assert owner.drain()["draining"] and not owner.drain(resume=True)["draining"]
        Client(server.url, "").pair(owner.make_pair_code()["code"])
        assert taken.by and server.thread.ident not in taken.by
    store.close()


def test_a_long_poll_answers_when_its_operation_moves(tmp_path, monkeypatch):
    monkeypatch.setattr("hostbox.api.routes.WAIT_POLL_SECONDS", 30)
    store, made, paused = Store(tmp_path / "db"), threading.Event(), threading.Event()
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    ensure_disk = runtime.ensure_disk

    async def held_disk(*args):
        paused.set()
        while not made.is_set():
            await asyncio.sleep(0.005)
        return await ensure_disk(*args)

    runtime.ensure_disk = held_disk
    with listening(lambda port: served(store, runtime, "sha256:b", port)) as server:
        owner = Client(server.url, "hbo_t")
        operation = owner.create({"name": "m"})
        assert paused.wait(10)
        with ThreadPoolExecutor(1) as pool:
            path = f"/v1/operations/{operation['id']}"
            polled = pool.submit(owner.request, "GET", path, params={"wait": "20s"})
            sleep(0.2)
            made.set()
            assert polled.result(timeout=5)["phase"] != "making_disk"
    store.close()
