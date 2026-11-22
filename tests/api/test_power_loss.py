"""A power loss keeps a prefix of the commits: everything up to the last sync of the
WAL. Modelled by cutting a copy of the WAL to its length at that sync. No checkpoint
runs in these tests, so the WAL only grows."""

import os
import shutil
from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

from fastapi.testclient import TestClient

import hostbox.engine.reaper as reaper
from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, SnapshotState, Template
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

AUTH = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
BASE = Template(
    id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256
)


class Recorded(Store):
    def __init__(self, path):
        super().__init__(path)
        self.kept = self._wal.stat().st_size

    def _fsync_wal(self) -> None:
        size = self._wal.stat().st_size
        super()._fsync_wal()
        self.kept = size


def power_lost(store: Recorded, path, to):
    for suffix in ("", "-wal"):
        shutil.copyfile(f"{path}{suffix}", f"{to}{suffix}")
    os.truncate(f"{to}-wal", store.kept)
    return to


def rig(tmp_path, monkeypatch):
    monkeypatch.setattr(reaper, "TICK_SECONDS", 3600)
    store = Recorded(tmp_path / "db")
    caps = Capabilities(False, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=(BASE,))
    budget = Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4)
    app = create_app(store, runtime, Host(budget=budget), "hbo_t")
    return store, runtime, app


def test_a_power_loss_keeps_what_was_answered(tmp_path, monkeypatch):
    store, _, app = rig(tmp_path, monkeypatch)
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as client:
        key = {"Idempotency-Key": "kept"}
        made = client.post("/v1/machines", json={"name": "kept"}, headers=key)
        assert made.status_code == 202
        client.portal.call(app.state.converger.settle)
    with store.transaction() as tx:
        tx.append_event(datetime.now(UTC), "unanswered", {})
    lost = power_lost(store, tmp_path / "db", tmp_path / "copy")
    with closing(Store(lost)) as after, after.transaction() as tx:
        assert tx.machine_by_ref("kept") is not None
        keys = tx._conn.execute("SELECT key FROM idempotency").fetchall()
        assert [key for (key,) in keys] == ["owner/kept"]
        assert tx.count_events("unanswered", datetime(2000, 1, 1, tzinfo=UTC)) == 0
    store.close()


def test_a_snapshot_is_removed_only_once_its_deletion_outlives_a_power_loss(
    tmp_path, monkeypatch
):
    store, runtime, app = rig(tmp_path, monkeypatch)
    real, lost = runtime.remove_snapshot, tmp_path / "copy"

    async def remove_snapshot(id):
        power_lost(store, tmp_path / "db", lost)
        await real(id)

    runtime.remove_snapshot = remove_snapshot
    with TestClient(app, headers=AUTH, client=("127.0.0.1", 1)) as client:
        made = client.post("/v1/machines", json={"name": "m"}, headers=key())
        id = made.json()["machineId"]
        client.portal.call(app.state.converger.settle)
        client.post(f"/v1/machines/{id}/stop", headers=key())
        client.portal.call(app.state.converger.settle)
        saved = client.post(f"/v1/machines/{id}/snapshots", json={"name": "s"},
                            headers=key()).json()["snapshotId"]  # fmt: skip
        client.portal.call(app.state.converger.settle)
        confirm = key() | {"X-Confirm-Delete": "s"}
        assert client.delete(f"/v1/snapshots/{saved}", headers=confirm).is_success
    with closing(Store(lost)) as after, after.transaction() as tx:
        assert [s.state for s in tx.snapshots()] == [SnapshotState.DELETING]
    store.close()


def key():
    return {"Idempotency-Key": uuid4().hex}
