import asyncio
import os
import time
from contextlib import suppress

import pytest
from rig import EPOCH, Rig, bounded
from test_docker_disk_faults import Copier, HelperEngine, QuotaFree

from hostbox.domain import types as t
from hostbox.runtime import base, docker
from hostbox.runtime.docker import snapshot_volumes

SNAP, DISK = "snapshots/sn_1", "disks/m_1"
MIB = 2**20


class Pool(QuotaFree):
    async def taken(self):
        return {}


async def left_behind(tmp_path):
    """A snapshot and a disk in the pool whose volumes another tool removed by name,
    as a release from before pool snapshots does on `hostbox snapshot rm`."""
    engine = HelperEngine()
    runtime = Copier(engine, Pool(tmp_path))
    await runtime.ensure_disk("m_1", 1, None)
    await runtime.save_snapshot("m_1", "sn_1")
    for folder in (SNAP, DISK):
        (tmp_path / folder / "kept").write_bytes(b"x" * MIB)
        for path in (tmp_path / folder / "kept", tmp_path / folder):
            os.utime(path, (time.time() - 60,) * 2)
    for name in [*snapshot_volumes("sn_1"), "hostbox-disk-m_1"]:
        del engine.volumes[name]
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    return rig, runtime, engine


@bounded
async def test_a_pool_folder_nothing_names_is_listed_with_its_size_and_removed(
    tmp_path,
):
    rig, runtime, _ = await left_behind(tmp_path)
    await rig.reconciler.tick()
    assert rig.reconciler.orphans["disks"] == rig.reconciler.orphans["snapshots"] == 1
    assert rig.reconciler.orphans["bytes"] >= 2 * MIB
    listed = await rig.reconciler.gc(False, False)
    assert listed["orphans"]["disks"] == ["m_1"]
    assert listed["orphans"]["snapshots"] == ["sn_1"]
    assert listed["orphanBytes"].keys() == {"m_1", "sn_1"}
    assert min(listed["orphanBytes"].values()) >= MIB
    (tmp_path / SNAP / "kept").write_bytes(b"x" * 4 * MIB)  # measured, not cached
    os.utime(tmp_path / SNAP / "kept", (time.time() - 60,) * 2)
    assert (await runtime.list_snapshots())[0].size_bytes >= 4 * MIB
    assert (tmp_path / SNAP).is_dir() and (tmp_path / DISK).is_dir()

    swept = await rig.reconciler.gc(True, True)
    removed = {"disks": ["m_1"], "snapshots": ["sn_1"], "templates": []}
    assert swept["removed"] == removed
    assert not (tmp_path / SNAP).exists() and not (tmp_path / DISK).exists()
    assert swept["orphans"]["disks"] == swept["orphans"]["snapshots"] == []
    rig.store.close()


@pytest.mark.parametrize("state", list(t.SnapshotState))
@bounded
async def test_a_folder_whose_snapshot_has_a_row_is_no_orphan(tmp_path, state):
    rig, _, _ = await left_behind(tmp_path)
    row = t.Snapshot(
        id="sn_1", name="sn_1", machine_id="m_1", template_id="base",
        template_version="1", disk_gib=1, size_bytes=5, state=state, created_at=EPOCH,
    )  # fmt: skip
    await rig.store.write(lambda tx: tx.insert_snapshot(row))
    found = await rig.reconciler.gc(False, True)
    assert found["orphans"]["snapshots"] == [] and (tmp_path / SNAP).is_dir()
    await rig.reconciler.tick()
    if state is t.SnapshotState.DELETING:  # the row's delete takes the folder
        assert not (tmp_path / SNAP).exists()
        with rig.store.read() as tx:
            assert tx.snapshots() == []
    else:
        assert (tmp_path / SNAP).is_dir()
    if state is t.SnapshotState.READY:
        assert rig.reconciler.gone == {"sn_1"}  # the missing case
    rig.store.close()


def volume(engine, name, install, device):
    labels, options = {"hostbox.install": install}, {"device": str(device)}
    engine.volumes[name] = {"Name": name, "Labels": labels, "Options": options}


KEPT_BY = {
    "something in it changed less than a tick ago": lambda e, r, p: [
        os.utime(p / f / "kept") for f in (SNAP, DISK)
    ],
    "a listing of volumes with warnings": lambda e, r, p: e.warnings.append("partial"),
    "a seal and a disk of another install": lambda e, r, p: [
        volume(e, "hostbox-snapshot-sn_1", "theirs", p / SNAP),
        volume(e, "hostbox-disk-m_1", "theirs", p / DISK),
    ],
    "a volume of any name on the folder": lambda e, r, p: [
        volume(e, "elsewhere-1", "", p / SNAP),
        volume(e, "elsewhere-2", "", p / DISK),
    ],
    "a volume on another spelling of the folder, or inside it": lambda e, r, p: [
        volume(e, "elsewhere-1", "", f"{p / SNAP}/."),
        volume(e, "elsewhere-2", "", f"{p}/disks/../{DISK}/kept"),
    ],
    "a save and a restore under way": lambda e, r, p: [
        volume(e, "hostbox-copy-sn_1", "ours", p / SNAP),
        volume(e, "hostbox-upper-m_1", "ours", p / DISK),
    ],
    "a move cut short": lambda e, r, p: [
        volume(e, "hostbox-moving-sn_1", "ours", p / SNAP),
        volume(e, "hostbox-upper-m_1", "ours", p / DISK),
    ],
    "a helper on their volumes": lambda e, r, p: [
        e.strand("copy-1", "ours", "hostbox-copy-sn_1"),
        e.strand("copy-2", "theirs", "hostbox-disk-m_1"),
    ],
    "a move and a restore in this process": lambda e, r, p: [
        r._moves.setdefault("sn_1", asyncio.Event()),
        r._reading.update(["sn_1"]),
        volume(e, "hostbox-upper-m_1", "ours", p / DISK),
    ],
}


@pytest.mark.parametrize("kept_by", KEPT_BY)
@bounded
async def test_a_pool_folder_something_names_is_never_an_orphan(tmp_path, kept_by):
    rig, runtime, engine = await left_behind(tmp_path)
    KEPT_BY[kept_by](engine, runtime, tmp_path)
    if engine.warnings:  # lists nothing, so nothing is decided from it
        for listing in (runtime.list_snapshots(), rig.reconciler.gc(True, True)):
            with pytest.raises(base.RuntimeUnavailable, match="in part"):
                await listing
    else:
        assert [s.snapshot_id for s in await runtime.list_snapshots()] == []
        answer = await rig.reconciler.gc(True, True)
        assert answer["removed"]["snapshots"] == answer["removed"]["disks"] == []
    ours = any("ours" in v["Labels"].values() for v in engine.volumes.values())
    for remove, id in [(runtime.remove_snapshot, "sn_1"), (runtime.remove_disk, "m_1")]:
        with suppress(base.DiskBusy, base.RuntimeUnavailable):  # decided here again
            if not ours:  # a volume of ours names it: a delete order takes it
                await remove(id)
    assert (tmp_path / SNAP).is_dir() and (tmp_path / DISK).is_dir()
    rig.store.close()


@bounded
async def test_gc_decides_at_the_removal_from_listings_taken_then(
    tmp_path, monkeypatch
):
    rig, _, engine = await left_behind(tmp_path)

    def named_meanwhile(folder, walk=docker.used):  # after the listing, before gc's
        if folder.name == "sn_1":  # removal
            volume(engine, "hostbox-snapshot-sn_1", "theirs", folder)
            engine.strand("copy-1", "theirs", "hostbox-snapshot-sn_1")
        return walk(folder)

    monkeypatch.setattr(docker, "used", named_meanwhile)
    answer = await rig.reconciler.gc(False, True)
    assert answer["removed"]["snapshots"] == [] and (tmp_path / SNAP).is_dir()
    kept = [(x["id"], "names its folder" in x["reason"]) for x in answer["kept"]]
    assert kept == [("sn_1", True)]
    rig.store.close()


@bounded
async def test_a_save_and_a_restore_take_the_lock_before_they_use_a_folder(tmp_path):
    runtime = Copier(HelperEngine(), Pool(tmp_path))
    await runtime.ensure_disk("m_1", 1, None)
    await runtime.save_snapshot("m_1", "sn_1")
    async with runtime.keeping:  # a copy that began would wait at the gate
        runtime.gate = asyncio.Event()
        tasks = [asyncio.create_task(runtime.save_snapshot("m_1", "sn_2")),
                 asyncio.create_task(runtime.ensure_disk("m_2", 1, "sn_1"))]
        await asyncio.sleep(0.05)
        assert not (tmp_path / "snapshots/sn_2").exists()
        assert not (tmp_path / "disks/m_2").exists()  # nor is a new disk's folder made
        assert not runtime._reading["sn_1"]
    runtime.gate.set()
    await asyncio.gather(*tasks)
