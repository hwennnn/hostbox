import threading
import tomllib
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

import hostbox.engine.reaper as reaper
import hostbox.store.store as store_module
from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

COSTS = Path(__file__).with_name("costs.toml")
FRAME = 24 + 4096  # a WAL frame: its header and one page
AUTH = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
BASE = Template(
    id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256
)


class CountingStore(Store):
    """Counts transactions, the commits that wrote on the durable connection, the
    WAL frames every commit appended, and the syncs of the WAL, which run on the
    sync thread and never on the loop. Every commit runs on the writer thread, and
    no checkpoint runs, so the WAL only grows."""

    counts = Counter()

    @contextmanager
    def _atomically(self, conn):
        size = self._wal.stat().st_size
        with super()._atomically(conn) as tx:
            yield tx
        self.counts["transactions"] += 1
        self.counts["frames"] += (self._wal.stat().st_size - size) // FRAME

    @contextmanager
    def read(self):
        with super().read() as tx:
            yield tx
        self.counts["transactions"] += 1

    def _wrote(self, promised: bool) -> None:
        super()._wrote(promised)
        self.counts["writes"] += promised

    def _fsync_wal(self) -> None:
        assert threading.current_thread().name.startswith("hostbox-sync")
        super()._fsync_wal()
        self.counts["fsyncs"] += 1


def steps(client):
    machine = {}

    def post(path, **body):
        key = {"Idempotency-Key": uuid4().hex}
        return client.post(path, json=body, headers=key).json()

    def create():
        machine.update(post("/v1/machines", name="counted"))

    def act(name):
        return lambda: post(f"/v1/machines/{machine['machineId']}/{name}")

    def run():
        path = f"/v1/machines/{machine['machineId']}/exec"
        assert client.post(path, json={"argv": ["true"]}).json()["exitCode"] == 0

    def delete():
        headers = {"Idempotency-Key": uuid4().hex, "X-Confirm-Delete": "counted"}
        client.delete(f"/v1/machines/{machine['machineId']}", headers=headers)

    return {
        "create": create, "exec": run, "stop": act("stop"), "start": act("start"),
        "delete": delete,
    }  # fmt: skip


def measured(tmp_path, monkeypatch) -> dict:
    monkeypatch.setattr(reaper, "TICK_SECONDS", 3600)
    monkeypatch.setattr(store_module, "CHECKPOINT_WRITES", 10**9)
    ticked, reap = threading.Event(), reaper.Reaper.reap

    async def first_tick(self):
        try:
            return await reap(self)
        finally:
            ticked.set()

    monkeypatch.setattr(reaper.Reaper, "reap", first_tick)
    store = CountingStore(tmp_path / "db")
    store.counts = Counter()
    caps = Capabilities(False, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=(BASE,))
    budget = Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4)
    app = create_app(store, runtime, Host(budget=budget), "hbo_t")
    costs = {}
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as client:
        client.get("/healthz")
        assert ticked.wait(30), "the reaper's first tick did not end"
        for name, step in steps(client).items():
            store.counts.clear()
            runtime.calls.clear()
            step()
            client.portal.call(app.state.converger.settle)
            calls = Counter(call for call, _ in runtime.calls)
            costs[name] = dict(store.counts) | {"runtime": dict(calls)}
    store.close()
    return costs


def test_costs_are_pinned(tmp_path, monkeypatch):
    """A group sync can cover two waits, so fsyncs is a ceiling."""
    measured_costs, pinned = measured(tmp_path, monkeypatch), tomllib.loads(
        COSTS.read_text()
    )
    for step, cost in pinned.items():
        got = measured_costs[step]
        assert got.pop("fsyncs", 0) <= cost.pop("fsyncs"), step
        assert got == cost, step
