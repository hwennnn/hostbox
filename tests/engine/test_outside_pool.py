import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from rig import bounded
from test_docker_snapshot_move import old_snapshot, restores, snapshot_row, ticking

from hostbox.api import watch
from hostbox.api.wire import stamp
from hostbox.cli import doctor

MOVING = "hostbox-moving-sn_1"

pytestmark = pytest.mark.usefixtures("no_volume_holders")


def answered(rig):
    host = SimpleNamespace(budget=rig.budget, disk_budget_gib=20)
    state = SimpleNamespace(
        store=rig.store, reconciler=rig.reconciler, runtime=rig.runtime,
        converger=rig.converger, now=rig.clock.now, host=host,
    )  # fmt: skip
    return watch.pool(state)["outsidePool"]


@bounded
async def test_a_snapshot_with_no_room_is_failed_with_its_reason_and_next_try(
    tmp_path,
):
    runtime, _ = await old_snapshot(tmp_path / "pool", "sn_2")
    runtime.pool.free = lambda: 0
    rig = await ticking(tmp_path, runtime, snapshot_row("sn_1"))
    found = answered(rig)
    assert found["snapshots"] == 1  # sn_2 has no row: no snapshot of the owner's
    (only,) = found["failed"]
    failed = dict(only)
    assert failed.pop("nextTryAt") == stamp(rig.clock.now() + timedelta(hours=1))
    assert failed.pop("reason").startswith("the disk pool has no room for it")
    assert failed == {"id": "sn_1", "name": "sn_1", "reasonCode": "no_room"}
    said = doctor.outside_said(found)
    assert "1 snapshot" in said and "sn_1: the disk pool has no room" in said
    assert "Free space in the pool on the host being checked" in said
    assert "hostbox snapshot rm" not in said and stamp(rig.clock.now()) not in said
    rig.store.close()


@bounded
async def test_a_volume_not_the_moves_own_is_named_with_what_to_do(tmp_path):
    runtime, engine = await old_snapshot(tmp_path / "pool")
    labels = {"hostbox.install": "theirs", "hostbox.moving": "sn_1"}
    engine.volumes[MOVING] = {"Name": MOVING, "Labels": labels, "Options": {}}
    rig = await ticking(tmp_path, runtime, snapshot_row("sn_1"))
    found = answered(rig)
    said = doctor.outside_said(found)
    assert found["failed"][0]["reasonCode"] == "not_own_volume" and MOVING in said
    rig.store.close()


@bounded
async def test_a_snapshot_waiting_or_moving_is_counted_as_waiting(tmp_path):
    runtime, _ = await old_snapshot(tmp_path / "pool")
    runtime.failing = True
    rig = await ticking(tmp_path, runtime, snapshot_row("sn_1"))
    assert [f["reasonCode"] for f in answered(rig)["failed"]] == ["copy_failed"]
    runtime.failing, runtime.gate = False, asyncio.Event()
    rig.clock.at += timedelta(hours=1)
    await rig.reconciler.tick()
    while not runtime.gate._waiters:
        await asyncio.sleep(0)
    assert answered(rig) == {"snapshots": 1, "failed": []}  # moving now
    assert "waits to move" in doctor.outside_said(answered(rig))
    runtime.gate.set()
    await rig.reconciler.moving
    assert answered(rig) == {"snapshots": 0, "failed": []}
    assert doctor.outside_said(answered(rig)) is None
    rig.store.close()


@bounded
async def test_a_snapshot_a_restore_reads_is_not_moved_and_waits(tmp_path):
    runtime, _ = await old_snapshot(tmp_path / "pool")
    runtime.gate = asyncio.Event()
    restoring = asyncio.create_task(restores(runtime, "m_2"))
    while len(runtime.copies) < 2:
        await asyncio.sleep(0)
    rig = await ticking(tmp_path, runtime, snapshot_row("sn_1"))
    assert answered(rig) == {"snapshots": 1, "failed": []}  # unpooled() has it
    runtime.gate.set()
    assert await restoring
    await rig.reconciler.tick()
    await rig.reconciler.moving
    assert answered(rig) == {"snapshots": 0, "failed": []}
    rig.store.close()
