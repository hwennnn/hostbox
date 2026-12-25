from dataclasses import replace
from datetime import timedelta

import pytest
from rig import EPOCH, Rig, bounded

from hostbox.domain import types as t
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.lifecycle import SAYS
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.runtime import base
from hostbox.runtime.fake import FakeRuntime

GIB = 2**30


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


def measuring(rig, **use):
    async def measure_disks():
        rig.measured += 1
        return use

    rig.measured = 0
    rig.runtime.measure_disks = measure_disks


def losing_the_response(rig, name):
    remove = getattr(rig.runtime, name)

    async def lost(id):
        await remove(id)
        raise base.RuntimeUnavailable("the removal worked and its response was lost")

    setattr(rig.runtime, name, lost)


async def deleting_snapshot(rig, id, size):
    await rig.runtime.plant_snapshot(id)
    rig.host.snapshots[id].files["/data/x"] = bytes(size)
    row = t.Snapshot(
        id=id, name=id, machine_id="m_1", template_id="base", template_version="1",
        disk_gib=1, size_bytes=size, state=t.SnapshotState.READY, created_at=EPOCH,
    )  # fmt: skip
    with rig.store.transaction() as tx:
        tx.insert_snapshot(row)
    await rig.tick()
    with rig.store.transaction() as tx:
        tx.retire_snapshot(id)


@bounded
async def test_use_is_written_bytes_not_the_size_asked_for(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 0
    rig.host.disks["m_1"].files["/data/x"] = bytes(1000)
    rig.clock.at += timedelta(minutes=5)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 1000


@bounded
async def test_an_orphan_and_a_snapshot_count_and_a_neighbour_does_not(rig):
    await rig.runtime.ensure_disk("m_gone", 1, None)
    rig.host.disks["m_gone"].files["/data/x"] = bytes(1000)
    await rig.runtime.plant_snapshot("sn_1")
    rig.host.snapshots["sn_1"].files["/data/x"] = bytes(500)
    neighbour = FakeRuntime(rig.runtime.capabilities(), "theirs", rig.host)
    await neighbour.ensure_disk("m_theirs", 1, None)
    rig.host.disks["m_theirs"].files["/data/x"] = bytes(5000)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 1000 + 500


@bounded
async def test_snapshots_of_an_empty_disk_count_as_nothing(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    for n in range(5):
        await rig.runtime.save_snapshot("m_1", f"sn_{n}")
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_it_measures_at_startup_and_every_five_minutes(rig):
    measuring(rig)
    await rig.tick()
    await rig.tick()
    assert rig.measured == 1
    rig.clock.at += timedelta(minutes=5)
    await rig.tick()
    assert rig.measured == 2


@bounded
async def test_a_failed_measurement_keeps_the_last_and_tries_again(rig):
    measuring(rig, m_gone=1000)
    await rig.tick()
    rig.clock.at += timedelta(minutes=5)

    async def unreachable():
        raise base.RuntimeUnavailable("busy")

    rig.runtime.measure_disks = unreachable
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 1000
    measuring(rig, m_gone=2000)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 2000


@bounded
async def test_a_disk_past_its_size_is_named_and_keeps_running(rig):
    await rig.play(T.CREATE)
    old = replace(rig.machine(), last_error_code=Why.START_FAILED,
                  last_error_message="old refusal")
    with rig.store.transaction() as tx:
        tx.write_machine(old)
    measuring(rig, m_1=GIB + 1)
    await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.last_error_code) == (S.RUNNING, Why.DISK_OVER_LIMIT)
    assert machine.last_error_message == SAYS[Why.DISK_OVER_LIMIT]
    assert len(rig.slots()) == 1
    rig.clock.at += timedelta(minutes=5)
    await rig.tick()
    assert rig.machine() == machine


@bounded
async def test_a_disk_at_its_size_is_not_over(rig):
    await rig.play(T.CREATE)
    measuring(rig, m_1=GIB)
    await rig.tick()
    assert rig.machine().last_error_code is None


@bounded
async def test_a_delete_frees_its_disk_with_no_new_measurement(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    measuring(rig, m_1=1000, m_2=500)
    await rig.tick()
    await rig.play(T.DELETE)
    assert rig.reconciler.disk_use_bytes == 500
    assert rig.reconciler.disk_use == {"m_2": 500}
    assert rig.measured == 1


@bounded
async def test_a_disk_counts_until_the_runtime_has_removed_it(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    measuring(rig, m_1=1000)
    await rig.tick()
    remove, seen = rig.runtime.remove_disk, []

    async def refused(id):
        seen.append(rig.reconciler.disk_use_bytes)
        rig.runtime.remove_disk = remove
        raise base.DiskBusy(id)

    rig.runtime.remove_disk = refused
    await rig.play(T.DELETE)
    assert seen == [1000]
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_a_lost_removal_response_still_frees_the_disk(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    measuring(rig, m_1=1000, m_2=500)
    await rig.tick()
    losing_the_response(rig, "remove_disk")
    await rig.play(T.DELETE)
    assert rig.machine().state is S.DELETED
    assert rig.reconciler.disk_use == {"m_2": 500}
    assert rig.measured == 1


@bounded
async def test_a_listing_that_fails_is_not_a_disk_gone(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    measuring(rig, m_1=1000)
    await rig.tick()
    listing, seen = rig.runtime.list_disks, []

    async def failing_once():
        seen.append(rig.reconciler.disk_use_bytes)
        if len(seen) == 1:
            raise base.RuntimeUnavailable("cannot list")
        return await listing()

    rig.runtime.list_disks = failing_once
    await rig.play(T.DELETE)
    assert seen[:2] == [1000, 1000]
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_a_measurement_in_flight_does_not_bring_a_deleted_disk_back(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    measuring(rig, m_1=1000)
    await rig.tick()

    async def overtaken():
        await rig.play(T.DELETE)
        return {"m_1": 1000}

    rig.runtime.measure_disks = overtaken
    rig.clock.at += timedelta(minutes=5)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_a_swept_snapshot_frees_its_size_with_no_new_measurement(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await deleting_snapshot(rig, "sn_1", 500)
    assert rig.reconciler.disk_use_bytes == 500
    await rig.reconciler.sweep_snapshots()
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_a_lost_snapshot_response_frees_it_at_the_next_sweep(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await deleting_snapshot(rig, "sn_1", 500)
    remove = rig.runtime.remove_snapshot
    losing_the_response(rig, "remove_snapshot")
    await rig.reconciler.sweep_snapshots()
    rig.runtime.remove_snapshot = remove
    await rig.reconciler.sweep_snapshots()
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_a_snapshot_swept_in_the_measuring_tick_does_not_count(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await deleting_snapshot(rig, "sn_1", 500)
    rig.clock.at += timedelta(minutes=5)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_gc_frees_what_it_removes(rig):
    await rig.runtime.ensure_disk("m_gone", 1, None)
    rig.host.disks["m_gone"].files["/data/x"] = bytes(1000)
    await rig.runtime.plant_snapshot("sn_gone")
    rig.host.snapshots["sn_gone"].files["/data/x"] = bytes(500)
    await rig.tick()
    assert rig.reconciler.disk_use_bytes == 1500
    await rig.reconciler.gc(disks=True, snapshots=False)
    assert rig.reconciler.disk_use_bytes == 500
    await rig.reconciler.gc(disks=False, snapshots=True)
    assert rig.reconciler.disk_use_bytes == 0


@bounded
async def test_gc_frees_what_it_removed_when_the_response_was_lost(rig):
    await rig.runtime.ensure_disk("m_gone", 1, None)
    rig.host.disks["m_gone"].files["/data/x"] = bytes(1000)
    await rig.runtime.plant_snapshot("sn_gone")
    rig.host.snapshots["sn_gone"].files["/data/x"] = bytes(500)
    await rig.tick()
    losing_the_response(rig, "remove_disk")
    losing_the_response(rig, "remove_snapshot")
    await rig.reconciler.gc(disks=True, snapshots=True)
    assert rig.reconciler.disk_use_bytes == 0
