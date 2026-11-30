import asyncio
import json
import shutil
from urllib.parse import parse_qs, urlsplit

import pytest
from rig import Rig, bounded

from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.runtime import base
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import DockerRuntime, disk_volumes, snapshot_volumes
from hostbox.runtime.uid_claims import UidBlock

VOLUMES = disk_volumes("m_1")
EVERY_OPERATION = pytest.mark.parametrize("landed", [False, True])
EVERY_VOLUME = pytest.mark.parametrize("volume", VOLUMES)
SPEC = base.InstanceSpec(
    "i-a", "m_1", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
)

pytestmark = pytest.mark.usefixtures("no_volume_holders")


class VolumeEngine:
    def __init__(self):
        self.volumes, self.launched = {}, []
        self.fault, self.faults_left, self.warnings = None, 0, []

    def fail(self, method, name, landed, times=1):
        self.fault, self.faults_left = (method, name, landed), times

    def apply(self, method, name, change):
        faulted = self.faults_left > 0 and self.fault[:2] == (method, name)
        if not faulted or self.fault[2]:
            change()
        if faulted:
            self.faults_left -= 1
            raise base.RuntimeUnavailable(f"{method} {name} was cut short")

    def matching(self, query):
        wanted = json.loads(parse_qs(query)["filters"][0]).get("label", [])
        pairs = [label.partition("=") for label in wanted]
        return [
            volume
            for volume in self.volumes.values()
            if all(
                volume["Labels"].get(key) == value if sign else key in volume["Labels"]
                for key, sign, value in pairs
            )
        ]

    async def request(self, method, path, body=None):
        url = urlsplit(path)
        name = url.path.rpartition("/")[2]
        if url.path in ("/containers/json", "/networks", "/images/json"):
            return 200, []
        if url.path.startswith("/containers/"):
            self.launched += [path] if method == "POST" else []
            return 404, None
        if url.path == "/volumes":
            warned = {"Warnings": self.warnings} if self.warnings else {}
            return 200, {"Volumes": [] if warned else self.matching(url.query)} | warned
        if url.path == "/volumes/create":
            made = body | {"Mountpoint": f"/v/{body['Name']}/_data"}
            made["Options"] = body.get("DriverOpts")
            name = body["Name"]
            self.apply(method, name, lambda: self.volumes.setdefault(name, made))
            return 201, made
        if method == "DELETE":
            self.apply(method, name, lambda: self.volumes.pop(name, None))
            return 204, None
        return (200, self.volumes[name]) if name in self.volumes else (404, None)


def mark(helper):
    return f"hostbox.helper={helper['of']}"


class HelperEngine(VolumeEngine):
    def __init__(self):
        super().__init__()
        self.helpers = {}

    def strand(self, name, install, *mounts):
        self.helpers[name] = {"Names": [f"/{name}"], "Id": name, "of": install} | {
            "mounts": mounts
        }

    async def request(self, method, path, body=None):
        url = urlsplit(path)
        name = url.path.rpartition("/")[2]
        if url.path == "/containers/json":
            wanted = json.loads(parse_qs(url.query)["filters"][0])
            return 200, [
                helper
                for helper in self.helpers.values()
                if set(wanted.get("label", [])) <= {mark(helper)}
                and set(wanted.get("volume", [])) & set(helper["mounts"])
            ]
        if method == "DELETE" and url.path.startswith("/containers/"):
            self.helpers.pop(name, None)
            return 204, None
        held = (name in helper["mounts"] for helper in self.helpers.values())
        if method == "DELETE" and any(held):
            return 409, {"message": "volume is in use"}
        return await super().request(method, path, body)


async def assert_listed_as_it_stands(runtime, engine):
    whole = engine.volumes.keys() == set(VOLUMES)
    disks = [(d.machine_id, d.complete) for d in await runtime.list_disks()]
    assert disks == ([("m_1", whole)] if engine.volumes else [])
    if not whole:
        with pytest.raises(base.DiskMissing):
            await runtime.ensure_instance(SPEC)
        assert engine.launched == []


async def cut_short_making(volume, landed):
    engine = VolumeEngine()
    runtime = DockerRuntime("ours", engine)
    engine.fail("POST", volume, landed)
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.ensure_disk("m_1", 1, None)
    await assert_listed_as_it_stands(runtime, engine)
    return runtime, engine


@EVERY_VOLUME
@EVERY_OPERATION
@bounded
async def test_a_disk_cut_short_while_being_made_can_be_finished(volume, landed):
    runtime, engine = await cut_short_making(volume, landed)
    await runtime.ensure_disk("m_1", 1, None)
    assert await runtime.list_disks() == [base.DiskInfo("m_1", 2**30)]
    assert engine.volumes.keys() == set(VOLUMES)


@EVERY_VOLUME
@EVERY_OPERATION
@bounded
async def test_a_disk_cut_short_while_being_made_can_be_removed(volume, landed):
    runtime, engine = await cut_short_making(volume, landed)
    await runtime.remove_disk("m_1")
    assert await runtime.list_disks() == []
    assert engine.volumes == {}


@EVERY_VOLUME
@EVERY_OPERATION
@bounded
async def test_a_disk_cut_short_while_being_removed_can_be_removed(volume, landed):
    engine = VolumeEngine()
    runtime = DockerRuntime("ours", engine)
    await runtime.ensure_disk("m_1", 1, None)
    engine.fail("DELETE", volume, landed)
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.remove_disk("m_1")
    await assert_listed_as_it_stands(runtime, engine)
    await runtime.remove_disk("m_1")
    assert await runtime.list_disks() == []
    assert engine.volumes == {}


@bounded
async def test_a_stranded_helper_goes_before_the_snapshot_it_holds():
    engine = HelperEngine()
    runtime = DockerRuntime("ours", engine)
    files = snapshot_volumes("sn_1")[0]
    await runtime._create_volume(files, Labels={})
    engine.strand("copy-of-sn_1", "ours", VOLUMES[0], files)
    await runtime.remove_snapshot("sn_1")
    assert engine.helpers == {}
    assert engine.volumes == {}


@bounded
async def test_a_stranded_helper_goes_before_the_disk_it_holds():
    engine = HelperEngine()
    runtime = DockerRuntime("ours", engine)
    await runtime.ensure_disk("m_1", 1, None)
    engine.strand("copy-of-m_1", "ours", VOLUMES[0], "hostbox-copy-sn_1")
    await runtime.remove_disk("m_1")
    assert engine.helpers == {}
    assert engine.volumes == {}


@bounded
async def test_a_helper_of_another_install_stays_and_the_call_stays_busy():
    engine = HelperEngine()
    runtime = DockerRuntime("ours", engine)
    files = snapshot_volumes("sn_1")[0]
    await runtime._create_volume(files, Labels={})
    engine.strand("copy-of-sn_1", "theirs", VOLUMES[0], files)
    with pytest.raises(base.DiskBusy):
        await runtime.remove_snapshot("sn_1")
    assert engine.helpers.keys() == {"copy-of-sn_1"}
    assert engine.volumes.keys() == {files}


class QuotaFree(DiskPool):
    async def _limit(self, machine_id, project, size_gib):
        pass


class Copier(DockerRuntime):
    """The copy itself runs in a real helper: tests/conformance has that."""

    def __init__(self, engine, pool=None):
        super().__init__("ours", engine, pool=pool, uids=UidBlock(3_000_000, 50_000))
        self.copies, self.failing, self.gate = [], False, None

    async def _copy(self, source, target, uids):
        self.copies.append((source, target, uids, sorted(self.engine.volumes)))
        if self.gate:
            await self.gate.wait()
        if self.failing:
            raise base.RuntimeUnavailable("the copy failed")
        return 5


async def saved_snapshot(pool=None):
    engine = HelperEngine()
    runtime = Copier(engine, pool)
    await runtime.ensure_disk("m_1", 1, None)
    await runtime.save_snapshot("m_1", "sn_1")
    return runtime, engine


def uid_of(engine, machine_id):
    return int(engine.volumes[f"hostbox-disk-{machine_id}"]["Labels"]["hostbox.uid"])


@bounded
async def test_a_snapshot_holds_its_files_in_no_machines_range():
    runtime, engine = await saved_snapshot()
    await runtime.ensure_disk("m_2", 1, "sn_1")
    files = snapshot_volumes("sn_1")[0]
    saved, restored = [copy[:3] for copy in runtime.copies]
    assert saved == (VOLUMES[0], files, (uid_of(engine, "m_1"), 3_000_000))
    upper = disk_volumes("m_2")[0]
    assert restored == (files, upper, (3_000_000, uid_of(engine, "m_2")))
    assert uid_of(engine, "m_1") != uid_of(engine, "m_2")


@bounded
async def test_a_pool_disk_is_restored_through_a_volume_on_its_folder(tmp_path):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    assert runtime.copies[0][0] == "hostbox-disk-m_1"
    await runtime.ensure_disk("m_2", 1, "sn_1")
    upper, disk = disk_volumes("m_2")[0], "hostbox-disk-m_2"
    assert runtime.copies[1][1] == upper
    assert upper in runtime.copies[1][3] and disk not in runtime.copies[1][3]
    assert upper not in engine.volumes
    assert engine.volumes[disk]["DriverOpts"]["device"] == str(pool.folder("m_2"))
    assert await runtime.list_disks() == [
        base.DiskInfo("m_1", 2**30),
        base.DiskInfo("m_2", 2**30),
    ]


@bounded
async def test_a_pool_restore_cut_short_is_half_made_and_goes(tmp_path):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    runtime.failing = True
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.ensure_disk("m_2", 1, "sn_1")
    found = {d.machine_id: d.complete for d in await runtime.list_disks()}
    assert found == {"m_1": True, "m_2": False}
    assert "hostbox-disk-m_2" not in engine.volumes
    engine.strand("copy-of-m_2", "ours", disk_volumes("m_2")[0])
    await runtime.remove_disk("m_2")
    assert engine.helpers == {}
    assert not pool.folder("m_2").exists()
    assert [d.machine_id for d in await runtime.list_disks()] == ["m_1"]


@bounded
async def test_a_stranded_helper_goes_before_the_folder_it_holds(tmp_path):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    engine.strand("copy-of-m_1", "ours", "hostbox-disk-m_1")
    await runtime.remove_disk("m_1")
    assert engine.helpers == {}
    assert not pool.folder("m_1").exists()
    assert "hostbox-disk-m_1" not in engine.volumes


@bounded
async def test_a_helper_of_another_install_keeps_the_folder_it_holds(tmp_path):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    engine.strand("copy-of-m_1", "theirs", "hostbox-disk-m_1")
    with pytest.raises(base.DiskBusy):
        await runtime.remove_disk("m_1")
    assert pool.folder("m_1").is_dir()
    assert "hostbox-disk-m_1" in engine.volumes


async def half_restored(pool):
    runtime, engine = await saved_snapshot(pool)
    runtime.failing = True
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.ensure_disk("m_2", 1, "sn_1")
    (pool.folder("m_2") / "kept").write_text("restored so far")
    return engine, DockerRuntime("theirs", engine, pool=pool)


@bounded
async def test_a_part_made_pool_disk_of_another_install_keeps_its_files(tmp_path):
    pool = QuotaFree(tmp_path)
    engine, stranger = await half_restored(pool)
    engine.strand("copy-of-m_2", "theirs", disk_volumes("m_2")[0])
    with pytest.raises(base.DiskBusy):
        await stranger.remove_disk("m_2")
    assert (pool.folder("m_2") / "kept").exists()
    assert disk_volumes("m_2")[0] in engine.volumes
    assert "copy-of-m_2" in engine.helpers


@bounded
async def test_a_stand_in_of_another_install_keeps_a_disk_of_ours(tmp_path):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    stand_in = disk_volumes("m_1")[0]
    labels = {"hostbox.install": "theirs", "hostbox.machine": "m_1"}
    engine.volumes[stand_in] = {"Name": stand_in, "Labels": labels}
    with pytest.raises(base.DiskBusy):
        await runtime.remove_disk("m_1")
    assert pool.folder("m_1").is_dir()
    assert {stand_in, "hostbox-disk-m_1"} <= engine.volumes.keys()


@bounded
async def test_a_whole_pool_disk_of_another_install_is_missing_to_a_removal(tmp_path):
    pool = QuotaFree(tmp_path)
    _, engine = await saved_snapshot(pool)
    await DockerRuntime("theirs", engine, pool=pool).remove_disk("m_1")
    assert pool.folder("m_1").is_dir()
    assert "hostbox-disk-m_1" in engine.volumes


@EVERY_OPERATION
@pytest.mark.parametrize("volume", snapshot_volumes("sn_1"))
@bounded
async def test_a_failed_snapshot_removal_stays_listed_until_it_ends(volume, landed):
    runtime, engine = await saved_snapshot()
    engine.fail("DELETE", volume, landed)
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.remove_snapshot("sn_1")
    files, seal = snapshot_volumes("sn_1")
    whole = (volume, landed) == (files, False)  # the copy goes first
    listed = [base.SnapshotInfo("sn_1", 5 * whole, whole)]
    kept = [] if (volume, landed) == (seal, True) else listed
    assert await runtime.list_snapshots() == kept
    await runtime.remove_snapshot("sn_1")
    assert await runtime.list_snapshots() == []
    assert not set(snapshot_volumes("sn_1")) & engine.volumes.keys()


@bounded
async def test_a_seal_with_no_copy_under_it_makes_no_disk():
    runtime, engine = await saved_snapshot()
    del engine.volumes[snapshot_volumes("sn_1")[0]]
    assert await runtime.list_snapshots() == [base.SnapshotInfo("sn_1", 0, False)]
    with pytest.raises(base.DiskMissing):
        await runtime.ensure_disk("m_2", 1, "sn_1")
    assert await runtime.list_disks() == [base.DiskInfo("m_1", 2**30)]


@pytest.mark.parametrize("taken, held", [("copy", 5), ("folder", 0), ("both", 0)])
@bounded
async def test_a_pool_snapshot_missing_a_part_is_hollow_and_holds_its_folder(
    tmp_path, taken, held
):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    if taken != "folder":
        del engine.volumes[snapshot_volumes("sn_1")[0]]
    if taken != "copy":
        (tmp_path / "snapshots" / "sn_1").rmdir()  # another tool removed it
    assert await runtime.list_snapshots() == [base.SnapshotInfo("sn_1", held, False)]
    with pytest.raises(base.DiskMissing):
        await runtime.ensure_disk("m_2", 1, "sn_1")
    assert len(runtime.copies) == 1
    await runtime.remove_snapshot("sn_1")
    assert await runtime.list_snapshots() == []
    assert not set(snapshot_volumes("sn_1")) & engine.volumes.keys()


@bounded
async def test_a_snapshot_saved_before_the_pool_is_whole_on_a_pool(tmp_path):
    runtime, engine = await saved_snapshot()
    runtime.pool = QuotaFree(tmp_path)
    assert await runtime.list_snapshots() == [base.SnapshotInfo("sn_1", 5)]
    await runtime.ensure_disk("m_2", 1, "sn_1")
    assert "hostbox-disk-m_2" in engine.volumes


@bounded
async def test_a_pool_it_cannot_see_fails_the_listing_and_calls_nothing_hollow(
    tmp_path,
):
    runtime, _ = await saved_snapshot(QuotaFree(tmp_path))
    shutil.rmtree(tmp_path / "snapshots")  # as when the pool is not mounted
    with pytest.raises(base.RuntimeUnavailable, match="mounted"):
        await runtime.list_snapshots()


@bounded
async def test_a_long_restore_holds_its_range_and_no_other_disk_waits():
    runtime, engine = await saved_snapshot()
    runtime.gate = asyncio.Event()
    restoring = asyncio.create_task(runtime.ensure_disk("m_2", 1, "sn_1"))
    while len(runtime.copies) < 2:
        await asyncio.sleep(0)
    await runtime.ensure_disk("m_3", 1, None)
    runtime.gate.set()
    await restoring
    ranges = {uid_of(engine, machine) for machine in ("m_1", "m_2", "m_3")}
    assert len(ranges) == 3 and runtime.held_uids == set()


def docker_rig(path):
    rig = Rig(path / "state.db")
    engine = VolumeEngine()
    rig.runtime = DockerRuntime(rig.store.meta.install_id, engine)
    rig.build()
    return rig, engine


@EVERY_VOLUME
@EVERY_OPERATION
@bounded
async def test_a_create_that_gives_up_can_still_be_deleted(volume, landed, tmp_path):
    rig, engine = docker_rig(tmp_path)
    engine.fail("POST", volume, landed, times=10**6)
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    whole = engine.volumes.keys() == set(VOLUMES)
    assert rig.machine().state is (S.STOPPED if whole else S.ERROR)

    engine.fail("POST", volume, landed, times=0)
    await rig.play(T.DELETE)
    assert rig.machine().state is S.DELETED
    assert engine.volumes == {}
    rig.store.close()


@EVERY_VOLUME
@bounded
async def test_a_create_that_recovers_makes_every_volume(volume, tmp_path):
    rig, engine = docker_rig(tmp_path)
    engine.fail("POST", volume, landed=False, times=2)
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    assert rig.machine().state is S.STOPPED
    assert engine.volumes.keys() == set(VOLUMES)
    rig.store.close()


@EVERY_VOLUME
@EVERY_OPERATION
@bounded
async def test_a_machine_is_deleted_only_with_its_last_volume(volume, landed, tmp_path):
    rig, engine = docker_rig(tmp_path)
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    engine.fail("DELETE", volume, landed, times=2)
    await rig.play(T.DELETE)
    assert rig.machine().state is S.DELETED
    assert engine.volumes == {}
    rig.store.close()


@bounded
async def test_a_pool_folder_that_would_not_go_keeps_the_seal_for_the_retry(tmp_path):
    pool = QuotaFree(tmp_path)
    runtime, engine = await saved_snapshot(pool)
    real = pool.remove

    async def stuck(*_):
        raise base.RuntimeUnavailable("the pool would not let go")

    pool.remove = stuck
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.remove_snapshot("sn_1")
    assert [s.snapshot_id for s in await runtime.list_snapshots()] == ["sn_1"]
    pool.remove = real
    await runtime.remove_snapshot("sn_1")
    assert await runtime.list_snapshots() == []
    assert not (tmp_path / "snapshots" / "sn_1").exists()
