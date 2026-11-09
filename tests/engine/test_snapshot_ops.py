import asyncio
from unittest.mock import AsyncMock

import pytest
from rig import EPOCH, Rig, bounded

from hostbox.domain import types as t
from hostbox.domain.errors import OperationErrorCode as OpError
from hostbox.domain.lifecycle import request
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.domain.types import SnapshotState as Saved
from hostbox.engine.converger import ATTEMPT_SECONDS
from hostbox.runtime import base
from hostbox.runtime.fake import Crashed
from hostbox.store.store import Refused


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


def rows(rig):
    with rig.store.transaction() as tx:
        return {row.id: row for row in tx.snapshots()}


async def saving(rig, listing=None):
    await rig.play(T.CREATE, want=Want.STOPPED)
    rig.runtime.list_instances = listing or rig.runtime.list_instances
    rig.ask(T.SNAPSHOT)
    id = f"sn_{rig.operations[-1][3:]}"
    row = t.Snapshot(
        id=id, name="saved", machine_id="m_1", template_id="base", template_version="1",
        disk_gib=5, size_bytes=0, state=Saved.SAVING, created_at=EPOCH,
    )  # fmt: skip
    with rig.store.transaction() as tx:
        tx.insert_snapshot(row)
    return id


@bounded
async def test_a_snapshot_copies_the_disk_and_the_machine_stays_stopped(rig):
    id = await saving(rig)
    rig.host.disks["m_1"].files["/data/x"] = bytes(1000)
    await rig.converger.settle()
    assert rig.operation().state == "succeeded"
    assert rig.operation().phase == "copying_disk"
    assert rig.machine().state is S.STOPPED
    assert (rows(rig)[id].state, rows(rig)[id].size_bytes) == (Saved.READY, 1000)
    assert (await rig.tick())["orphans"]["snapshots"] == []


@bounded
async def test_a_restart_after_the_copy_still_commits_it(rig):
    rig.runtime.faults.crash_after.add("save_snapshot")
    id = await saving(rig)
    with pytest.raises(Crashed):
        await rig.converger.settle()
    assert rows(rig)[id].state is Saved.SAVING
    rig.restart()
    await rig.converger.settle()
    assert rows(rig)[id].state is Saved.READY


@bounded
async def test_a_copy_that_keeps_failing_ends_failed_and_is_swept(rig):
    rig.runtime.save_snapshot = AsyncMock(side_effect=base.RuntimeUnavailable("down"))
    id = await saving(rig)
    await rig.converger.settle()
    assert rig.operation().error_code is OpError.DISK_FAILED
    assert (rig.machine().state, rig.machine().last_error_code) == (S.STOPPED, None)
    assert rows(rig)[id].state is Saved.DELETING

    rig.runtime.faults.fail_next.add("remove_snapshot")
    await rig.tick()
    assert id in rows(rig)
    await rig.tick()
    assert rows(rig) == {}


@bounded
async def test_a_delete_replaces_a_saving_snapshot_and_sweeps_it(rig):
    id = await saving(rig)
    read, caps = rig.machine(), rig.runtime.capabilities()
    outcome = request(read, T.DELETE, caps, operation_id="op_d", now=EPOCH)
    with rig.store.transaction() as tx:
        assert tx.submit(read, *outcome)
    await rig.converger.settle()
    assert rows(rig)[id].state is Saved.DELETING
    assert (await rig.tick())["orphans"]["snapshots"] == []
    assert rows(rig) == {}
    assert await rig.runtime.list_snapshots() == []


@bounded
async def test_a_delete_during_a_copy_keeps_the_row_until_the_copy_has_ended(rig):
    entered, resume = asyncio.Event(), asyncio.Event()
    copy = rig.runtime.save_snapshot

    async def held(*args):
        entered.set()
        await resume.wait()
        return await copy(*args)

    rig.runtime.save_snapshot = held
    id = await saving(rig)
    await entered.wait()
    read, caps = rig.machine(), rig.runtime.capabilities()
    outcome = request(read, T.DELETE, caps, operation_id="op_d", now=EPOCH)
    with rig.store.transaction() as tx:
        assert tx.submit(read, *outcome)

    await rig.reconciler.sweep_snapshots()
    assert id in rows(rig)

    resume.set()
    await rig.converger.settle()
    assert rig.machine().state is S.DELETED
    assert (await rig.tick())["orphans"]["snapshots"] == []
    assert rows(rig) == {}
    assert await rig.runtime.list_snapshots() == []


def start(rig):
    read, caps = rig.machine(), rig.runtime.capabilities()
    outcome = request(read, T.START, caps, operation_id="op_s", now=EPOCH)
    with rig.store.transaction() as tx:
        assert tx.submit(read, *outcome)
    rig.converger.kick(read.id)


@bounded
async def test_a_save_ends_at_its_deadline_while_the_runtime_is_unlisted(rig):
    listing = rig.runtime.list_instances

    async def unavailable():
        raise base.RuntimeUnavailable("the engine does not answer")

    id = await saving(rig, unavailable)
    await rig.until(lambda: sum(rig.clock.naps) > 30)
    assert rig.operation().state in ("queued", "running")
    with pytest.raises(Refused) as refused:
        start(rig)
    assert refused.value.code == "operation_conflict"

    ended = ("succeeded", "failed")
    await rig.until(lambda: rig.operation().state in ended or sum(rig.clock.naps) > 600)
    assert (rig.operation().state, rig.operation().error_code) == (
        "failed", OpError.DISK_FAILED
    )  # fmt: skip
    assert ATTEMPT_SECONDS <= sum(rig.clock.naps) <= ATTEMPT_SECONDS + 30
    assert (rig.machine().state, rig.machine().last_error_code) == (S.STOPPED, None)
    assert rows(rig)[id].state is Saved.DELETING

    rig.runtime.list_instances = listing
    await rig.tick()
    assert rows(rig) == {}
    start(rig)
    await rig.converger.settle()
    assert rig.machine().state is S.RUNNING
