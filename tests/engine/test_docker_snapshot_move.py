import asyncio
import logging
import re
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from rig import EPOCH, Rig, bounded
from test_docker_disk_faults import (
    EVERY_OPERATION,
    Copier,
    HelperEngine,
    QuotaFree,
    VolumeEngine,
)

from hostbox.domain import types as t
from hostbox.runtime import base
from hostbox.runtime.docker import (
    SNAPSHOT_BYTES,
    DockerRuntime,
    prunable,
    snapshot_volumes,
)

FILES, SEAL = snapshot_volumes("sn_1")
MOVING, MOVED = "hostbox-moving-sn_1", "hostbox-moved-sn_1"
STEPS = [
    ("POST", MOVING), ("POST", MOVED), ("DELETE", SEAL), ("DELETE", FILES),
    ("POST", FILES), ("POST", SEAL), ("DELETE", MOVED), ("DELETE", MOVING),
]  # fmt: skip

pytestmark = pytest.mark.usefixtures("no_volume_holders")


class Pool(QuotaFree):
    async def taken(self):
        return {}


class Mover(Copier):

    def __init__(self, engine, pool=None, held=None):
        super().__init__(engine, pool)
        self.held = held if held is not None else {"hostbox-upper-m_1": "m_1 files"}
        self.pruned = False

    def _folder(self, name):
        device = (self.engine.volumes[name].get("Options") or {}).get("device")
        return device and Path(device) / "kept"

    async def _copy(self, source, target, uids):
        if self.failing:  # after writing half of 1 MiB
            (self._folder(target).parent / "partial").write_bytes(b"x" * 2**19)
        size = await super()._copy(source, target, uids)
        if self.pruned:  # and the helper's mount made it again, empty
            self.engine.volumes[source] = {"Name": source, "Labels": {}}
            self.held[source], size = "", 0
        if source not in self.engine.volumes:
            raise base.RuntimeUnavailable(f"{source} is empty")
        folder = self._folder(source)
        files = folder.read_text() if folder else self.held[source]
        if into := self._folder(target):
            into.write_text(files)
        self.held[target] = files
        return size

    async def _same(self, source, target):
        kept = self._folder(target)
        if not (kept and kept.exists() and kept.read_text() == self.held[source]):
            raise base.RuntimeUnavailable("the copy differs from its source")


async def old_snapshot(tmp_path, *more):
    runtime = Mover(engine := VolumeEngine())
    await runtime.ensure_disk("m_1", 1, None)
    for id in ("sn_1", *more):
        await runtime.save_snapshot("m_1", id)
    runtime.pool = Pool(tmp_path)
    tmp_path.mkdir(exist_ok=True)
    return runtime, engine


async def restores(runtime, machine_id):
    await runtime.ensure_disk(machine_id, 1, "sn_1")
    return (runtime.pool.folder(machine_id) / "kept").read_text() == "m_1 files"


def in_the_pool(engine, tmp_path):
    folder = str(tmp_path / "snapshots" / "sn_1")
    mine = {n: v for n, v in engine.volumes.items() if n.endswith("-sn_1")}
    assert mine.keys() == {FILES, SEAL}
    return all(v["Options"]["device"] == folder for v in mine.values())


@pytest.mark.parametrize(
    "step, then", [(s, "finish") for s in STEPS] + [(s, "remove") for s in STEPS[:5]]
)
@EVERY_OPERATION
@bounded
async def test_a_move_cut_short_anywhere_stays_whole_and_is_finished_or_removed(
    tmp_path, step, then, landed
):
    runtime, engine = await old_snapshot(tmp_path)
    engine.fail(*step, landed)
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.pool_snapshot("sn_1")
    restarted = Mover(engine, runtime.pool, runtime.held)
    assert await restarted.list_snapshots() == [base.SnapshotInfo("sn_1", 5)]
    if then == "remove":
        await restarted.remove_snapshot("sn_1")
        assert not [n for n in engine.volumes if n.endswith("-sn_1")]
        assert not (tmp_path / "snapshots" / "sn_1").exists()
        return
    assert await restores(restarted, "m_2")
    await restarted.pool_snapshot("sn_1")
    assert in_the_pool(engine, tmp_path) and await restarted.unpooled() == []
    assert await restores(restarted, "m_3")


@bounded
async def test_a_finished_move_says_its_snapshot_bytes_and_seconds(tmp_path, caplog):
    runtime, engine = await old_snapshot(tmp_path)
    caplog.set_level(logging.INFO)
    await runtime.pool_snapshot("sn_1")
    await runtime.pool_snapshot("sn_1")  # nothing left to move: nothing said
    assert in_the_pool(engine, tmp_path)
    (said,) = [r for r in caplog.records if "into the pool" in r.getMessage()]
    assert (said.name, said.levelno) == ("hostbox.runtime.docker", logging.INFO)
    line = r"moved snapshot sn_1 into the pool: 5 bytes in \d+\.\d s"
    assert re.fullmatch(line, said.getMessage())


@pytest.mark.parametrize("why", ["copy failed", "no room", "went", "is gone", "differ"])
@bounded
async def test_a_move_that_cannot_be_made_leaves_the_snapshot_as_it_was(
    tmp_path, why
):
    runtime, engine = await old_snapshot(tmp_path)
    before = dict(engine.volumes)
    runtime.failing, runtime.pruned = why == "copy failed", why == "is gone"
    runtime.pool.free = lambda: 4 if why == "no room" else 2**40
    runtime.pool.holds = lambda _: why != "went"  # as when the folder goes mid-copy
    runtime._copy = AsyncMock(return_value=0) if why == "differ" else runtime._copy
    with pytest.raises(base.RuntimeUnavailable, match=why):
        await runtime.pool_snapshot("sn_1")
    made = {n for n in engine.volumes if n.endswith("-sn_1")} - before.keys()
    assert made <= {MOVING, MOVED} and engine.volumes[SEAL] == before[SEAL]
    assert prunable(engine.volumes[SEAL]) and prunable(engine.volumes[FILES])
    assert await runtime.unpooled() == ([] if runtime.pruned else ["sn_1"])
    if why in ("copy failed", "is gone", "differ"):  # before the move's seal
        assert not made and not (tmp_path / "snapshots" / "sn_1").exists()


@pytest.mark.parametrize("cut", [False, True])
@bounded
async def test_a_failed_copy_strands_no_bytes_and_the_next_has_room(tmp_path, cut):
    runtime, engine = await old_snapshot(tmp_path)
    size, folder, runtime.failing = 2**20, tmp_path / "snapshots" / "sn_1", True
    engine.volumes[SEAL]["Labels"][SNAPSHOT_BYTES] = str(size)
    runtime.pool.free = lambda: size - sum(f.stat().st_size for f in folder.rglob("*"))
    cut and engine.fail("DELETE", MOVING, landed=False)  # leftovers stay, as on a kill
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.pool_snapshot("sn_1")
    assert (MOVING in engine.volumes) == cut == (folder / "partial").exists()
    runtime.failing = False
    await runtime.pool_snapshot("sn_1")
    assert in_the_pool(engine, tmp_path) and await restores(runtime, "m_2")


@pytest.mark.parametrize("name", [MOVING, MOVED])
@pytest.mark.parametrize("owner", ["theirs", "ours"])
@bounded
async def test_a_volume_not_this_moves_own_is_left_and_so_is_the_snapshot(
    tmp_path, name, owner
):
    runtime, engine = await old_snapshot(tmp_path / "pool")
    (elsewhere := tmp_path / "theirs").mkdir()
    (elsewhere / "kept").write_text("their files")
    labels = {"hostbox.install": owner, "hostbox.moving": "sn_1"}
    options = {"type": "none", "o": "bind", "device": str(elsewhere)}
    engine.volumes[name] = {"Name": name, "Labels": labels, "Options": options}
    before = dict(engine.volumes)
    with pytest.raises(base.RuntimeUnavailable, match=name):
        await runtime.pool_snapshot("sn_1")
    assert (elsewhere / "kept").read_text() == "their files"
    assert {n: engine.volumes.get(n) for n in before} == before


@bounded
async def test_a_cut_move_is_checked_again_before_it_is_finished(tmp_path):
    runtime, engine = await old_snapshot(tmp_path)
    engine.fail("DELETE", SEAL, landed=False)
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.pool_snapshot("sn_1")
    for name in (MOVING, MOVED):
        kept, engine.volumes[name]["Options"] = engine.volumes[name]["Options"], {}
        with pytest.raises(base.RuntimeUnavailable, match=name):
            await runtime.pool_snapshot("sn_1")
        engine.volumes[name]["Options"] = kept
    (tmp_path / "snapshots" / "sn_1" / "kept").write_text("")
    with pytest.raises(base.MoveFailed, match="differs") as failed:
        await runtime.pool_snapshot("sn_1")
    assert failed.value.code == "copy_failed"
    assert MOVED not in engine.volumes and prunable(engine.volumes[SEAL])
    await runtime.pool_snapshot("sn_1")
    assert in_the_pool(engine, tmp_path) and await restores(runtime, "m_2")


@bounded
async def test_a_move_waits_for_a_restore_and_a_restore_for_a_move(tmp_path):
    runtime, engine = await old_snapshot(tmp_path)
    runtime.gate = asyncio.Event()
    restoring = asyncio.create_task(restores(runtime, "m_2"))
    while len(runtime.copies) < 2:
        await asyncio.sleep(0)
    await runtime.pool_snapshot("sn_1")
    assert MOVING not in engine.volumes
    runtime.gate.set()
    assert await restoring
    runtime.gate = asyncio.Event()
    moving = asyncio.create_task(runtime.pool_snapshot("sn_1"))
    while len(runtime.copies) < 3:
        await asyncio.sleep(0)
    with pytest.raises(base.DiskBusy):
        await runtime.remove_snapshot("sn_1")
    restoring = asyncio.create_task(restores(runtime, "m_3"))
    await asyncio.sleep(0.01)
    assert len(runtime.copies) == 3
    runtime.gate.set()
    await moving
    assert await restoring and runtime.copies[3][0] == FILES
    assert in_the_pool(engine, tmp_path)


def snapshot_row(id, state=t.SnapshotState.READY):
    return t.Snapshot(
        id=id, name=id, machine_id="m_1", template_id="base", template_version="1",
        disk_gib=1, size_bytes=5, state=state, created_at=EPOCH,
    )  # fmt: skip


async def ticking(tmp_path, runtime, *rows):
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    for row in rows:
        await rig.store.write(lambda tx, row=row: tx.insert_snapshot(row))
    await rig.reconciler.tick()
    await rig.reconciler.moving
    return rig


@bounded
async def test_only_a_whole_ready_snapshot_with_a_row_is_moved(tmp_path):
    runtime, engine = await old_snapshot(tmp_path / "pool", "sn_2", "sn_3", "sn_4")
    del engine.volumes[snapshot_volumes("sn_4")[0]]
    saving = snapshot_row("sn_2", t.SnapshotState.SAVING)
    rows = snapshot_row("sn_1"), saving, snapshot_row("sn_4")
    rig = await ticking(tmp_path, runtime, *rows)
    assert await runtime.unpooled() == ["sn_2", "sn_3"]
    assert snapshot_volumes("sn_4")[1] in engine.volumes
    rig.store.close()


@bounded
async def test_a_failed_move_is_tried_again_an_hour_later(tmp_path):
    runtime, _ = await old_snapshot(tmp_path / "pool")
    runtime.failing = True
    rig = await ticking(tmp_path, runtime, snapshot_row("sn_1"))
    assert "copy failed" in rig.reconciler.unmoved["sn_1"][1]
    tries = len(runtime.copies)
    await rig.reconciler.tick()
    await rig.reconciler.moving
    assert len(runtime.copies) == tries
    runtime.failing, rig.clock.at = False, rig.clock.at + timedelta(hours=1)
    await rig.reconciler.tick()
    await rig.reconciler.moving
    assert rig.reconciler.unmoved == {} and await runtime.unpooled() == []
    rig.store.close()


@bounded
async def test_a_pool_with_no_room_for_a_folder_waits_the_hour_too(tmp_path):
    runtime, _ = await old_snapshot(tmp_path / "pool")
    real, tries = runtime.pool_snapshot, []

    async def full(snapshot_id):
        tries.append(snapshot_id)
        raise OSError(28, "No space left on device")

    runtime.pool_snapshot = full
    rig = await ticking(tmp_path, runtime, snapshot_row("sn_1"))
    assert "No space left" in rig.reconciler.unmoved["sn_1"][1]
    await rig.reconciler.tick()
    await rig.reconciler.moving
    assert tries == ["sn_1"]
    runtime.pool_snapshot, rig.clock.at = real, rig.clock.at + timedelta(hours=1)
    await rig.reconciler.tick()
    await rig.reconciler.moving
    assert rig.reconciler.unmoved == {} and await runtime.unpooled() == []
    rig.store.close()


@pytest.mark.parametrize("failure", ["volume", "pool"])
@bounded
async def test_cancelled_move_stops_even_when_cleanup_fails(tmp_path, failure):
    runtime, engine = await old_snapshot(tmp_path / "pool", "sn_2")
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    seal = engine.volumes[SEAL]
    copying = asyncio.Event()
    attempted = []

    async def copy(source, target, uids):
        attempted.append(source)
        if source != FILES:
            raise AssertionError("second snapshot started after cancellation")
        copying.set()
        await asyncio.Future()

    runtime._copy = copy
    moving = asyncio.create_task(rig.reconciler._move({"sn_1", "sn_2"}))
    try:
        await copying.wait()
        released = runtime._moves["sn_1"]
        error = base.RuntimeUnavailable("private engine detail")
        if failure == "volume":
            owner = runtime._owner

            async def lookup(name):
                if name == MOVING:
                    raise error
                return await owner(name)

            runtime._owner = lookup
        else:
            runtime.pool.remove = AsyncMock(side_effect=error)
        moving.cancel("stop migration")
        with pytest.raises(asyncio.CancelledError, match="stop migration") as caught:
            await moving
        assert caught.value.__notes__ == ["Snapshot migration cleanup also failed"]
        assert released.is_set() and not runtime._moves
        assert attempted == [FILES] and not rig.reconciler.unmoved
        assert engine.volumes[SEAL] is seal and MOVED not in engine.volumes
        assert runtime.held[FILES] == "m_1 files"
    finally:
        if not moving.done():
            moving.cancel()
            await asyncio.gather(moving, return_exceptions=True)
        rig.store.close()


@pytest.mark.parametrize("stage", ["helper", "volume", "pool"])
@bounded
async def test_interrupted_move_recovers(tmp_path, stage):
    runtime, old = await old_snapshot(tmp_path / "pool", "sn_2")
    runtime.engine = engine = HelperEngine()
    engine.volumes = old.volumes
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    pending = (EPOCH, "prior", "other")
    rig.reconciler.unmoved["sn_2"] = pending
    blocked, writer = asyncio.Event(), Mock()
    original, remove = engine.request, runtime.pool.remove
    name = f"copy-{MOVING}"

    async def block(*args):
        blocked.set()
        await asyncio.Future()

    async def request(method, path, body=None, attach=False):
        if attach:
            engine.strand(name, runtime.install_id, MOVING)
            return Mock(readexactly=block), writer
        if method == "DELETE" and name in path and engine.helpers:
            writer.close.assert_called_once_with()
            assert not runtime._copying
            raise base.RuntimeUnavailable("private helper detail")
        if method == "DELETE" and path == f"/volumes/{MOVING}":
            await block()
        return await original(method, path, body)

    async def copy(source, target, uids):
        assert source == FILES
        if stage == "helper":
            return await DockerRuntime._copy(runtime, source, target, uids)
        if stage == "pool":
            runtime.pool.remove = block
        raise base.RuntimeUnavailable("copy failed")

    runtime.list_templates = AsyncMock(return_value=["image"])
    runtime.plain = AsyncMock(return_value=[])
    engine.request, runtime._copy = request, copy
    moving = asyncio.create_task(rig.reconciler._move({"sn_1", "sn_2"}))
    try:
        await blocked.wait()
        released = runtime._moves["sn_1"]
        moving.cancel("stop move")
        with pytest.raises(asyncio.CancelledError, match="stop move") as caught:
            await moving
        if stage == "helper":
            assert caught.value.__notes__ == [
                "Docker copy helper removal also failed",
                "Snapshot migration cleanup also failed",
            ]
            assert name in engine.helpers
        assert released.is_set() and not runtime._moves and not runtime._copying
        assert rig.reconciler.unmoved == {"sn_2": pending}
        assert SEAL in engine.volumes and MOVED not in engine.volumes
        engine.request, runtime.pool.remove = original, remove
        del runtime._copy
        assert await runtime.pool_snapshot("sn_1")
        assert not engine.helpers and in_the_pool(engine, tmp_path / "pool")
        assert await restores(runtime, "m_2")
    finally:
        if not moving.done():
            moving.cancel()
            await asyncio.gather(moving, return_exceptions=True)
        rig.store.close()
