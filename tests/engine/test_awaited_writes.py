"""Decisions made on the loop before an awaited write and acted on after it."""

import asyncio
import threading
from dataclasses import replace

import pytest
from rig import Rig, bounded
from test_snapshot_ops import rows

from hostbox.domain import types as t
from hostbox.domain.lifecycle import request
from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationPhase as Phase
from hostbox.domain.types import OperationType as T


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


def snapshot_asked(rig) -> str:
    rig.ask(T.SNAPSHOT)
    snapshot = t.Snapshot(
        id=f"sn_{rig.operations[-1][3:]}", name="saved", machine_id="m_1",
        template_id="base", template_version="1", disk_gib=5, size_bytes=0,
        state=t.SnapshotState.SAVING, created_at=rig.machine().updated_at,
    )  # fmt: skip
    with rig.store.transaction() as tx:
        tx.insert_snapshot(snapshot)
    return snapshot.id


async def copying(rig):
    """A snapshot whose copy is under way, and the event that lets it finish."""
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    began, go, save = asyncio.Event(), asyncio.Event(), rig.runtime.save_snapshot

    async def slow(*args):
        began.set()
        await go.wait()
        return await save(*args)

    rig.runtime.save_snapshot = slow
    return snapshot_asked(rig), began, go


def held(store):
    """Holds the writer thread outside any transaction, so the loop's reads and
    the test's own transaction() still run, and returns its release."""
    entered, release = threading.Event(), threading.Event()
    store._writer.submit(lambda: (entered.set(), release.wait(10)))
    assert entered.wait(2)
    return release.set


def asked(store):
    """An event set once the next step is put on the writer thread."""
    submitted, submit = asyncio.Event(), store.submit

    def watched(*args, **kwargs):
        store.submit = submit
        submitted.set()
        return submit(*args, **kwargs)

    store.submit = watched
    return submitted


def launches(rig):
    calls = rig.runtime.calls
    return [kept["spec"] for name, kept in calls if name == "ensure_instance"]


async def queued_behind_a_held_writer(rig, kind):
    """An admission whose grant is asked for while the writer is held."""
    kick, rig.converger.kick = rig.converger.kick, lambda _: None
    rig.ask(kind)
    waiting = replace(rig.operation(), phase=Phase.WAITING_FOR_SLOT)
    with rig.store.transaction() as tx:
        assert tx.write_operation(waiting)
    rig.converger.kick = kick
    release = held(rig.store)
    submitted = asked(rig.store)
    admission = asyncio.create_task(rig.converger.admit())
    await submitted.wait()
    return release, admission


@bounded
async def test_a_grant_asked_before_a_drain_does_not_start_a_queued_start(rig):
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    release, admission = await queued_behind_a_held_writer(rig, T.START)
    drain = asyncio.create_task(rig.converger.drain(True))
    await asyncio.sleep(0)
    release()
    await asyncio.gather(admission, drain)
    await rig.converger.settle()

    assert (rig.machine().state, rig.machine().instance_id) == (S.STOPPED, None)
    assert rig.operation().error_code == "host_unavailable"
    assert rig.slots() == [] and launches(rig) == []


@bounded
async def test_a_grant_asked_before_a_drain_leaves_a_queued_resume_waiting(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    before = len(launches(rig))
    release, admission = await queued_behind_a_held_writer(rig, T.RESUME)
    drain = asyncio.create_task(rig.converger.drain(True))
    await asyncio.sleep(0)
    release()
    await asyncio.gather(admission, drain)
    await rig.converger.settle()

    assert (rig.machine().state, rig.machine().instance_id) == (S.RESUMING, None)
    assert rig.operation().state == "queued"
    assert rig.slots() == [] and len(launches(rig)) == before

    await rig.converger.drain(False)
    await rig.converger.settle()
    assert rig.machine().state is S.RUNNING
    assert launches(rig)[-1].restore is True


@bounded
async def test_a_delete_behind_the_copy_phase_write_leaves_no_snapshot(rig):
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    release = held(rig.store)
    submitted = asked(rig.store)
    snapshot_asked(rig)
    await submitted.wait()

    read = rig.machine()
    row, operation = request(
        read, T.DELETE, rig.runtime.capabilities(), operation_id="op_delete",
        now=read.updated_at,
    )  # fmt: skip
    deleted = rig.store.submit(lambda tx: tx.submit(read, row, operation))
    release()
    deleted.result(2)  # Both commit before the loop turns again.
    await rig.reconciler.sweep_snapshots()
    await rig.converger.settle()
    await rig.reconciler.sweep_snapshots()

    assert rig.machine().state is S.DELETED
    assert rows(rig) == {} and rig.converger.saving == set()
    assert [s.snapshot_id for s in await rig.runtime.list_snapshots()] == []


@bounded
async def test_a_cancelled_copy_gives_up_its_protection(rig):
    id, began, _ = await copying(rig)
    await began.wait()
    assert rig.converger.saving == {id}
    rig.converger.cancel()
    with pytest.raises(asyncio.CancelledError):
        await rig.converger.settle()
    assert rig.converger.saving == set()
