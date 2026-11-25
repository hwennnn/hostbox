import pytest
from rig import EPOCH, ROW, Rig, bounded
from test_docker_disk_faults import Copier, HelperEngine, uid_of
from test_docker_pool_orphans import Pool

from hostbox.domain import types as t
from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.runtime import base

WARNED = "a volume driver did not answer"


@bounded
async def test_a_listing_of_volumes_with_warnings_hands_out_no_uid_range(tmp_path):
    """After a reboot no claim is left in /run, so the labels alone say which ranges
    are held, and a listing that leaves out a disk would hand out its range."""
    engine = HelperEngine()
    await Copier(engine, Pool(tmp_path)).ensure_disk("m_1", 1, None)
    runtime = Copier(engine, Pool(tmp_path))
    engine.warnings.append(WARNED)
    with pytest.raises(base.RuntimeUnavailable, match="in part"):
        await runtime.ensure_disk("m_2", 1, None)
    assert sorted(engine.volumes) == ["hostbox-disk-m_1"]
    assert runtime.held_uids == set()
    assert not (tmp_path / "disks" / "m_2").exists()
    engine.warnings.clear()
    await runtime.ensure_disk("m_2", 1, None)
    assert uid_of(engine, "m_2") != uid_of(engine, "m_1")


@bounded
async def test_a_listing_of_volumes_with_warnings_keeps_what_the_last_tick_found(
    tmp_path,
):
    engine = HelperEngine()
    runtime = Copier(engine, Pool(tmp_path))
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    await runtime.ensure_disk("m_1", 1, None)
    await runtime.save_snapshot("m_1", "sn_1")
    stopped = dict(state=S.STOPPED, desired_state=DesiredState.STOPPED)
    machine = t.Machine(**ROW | dict(id="m_1", name="m_1") | stopped)
    snapshot = t.Snapshot(
        id="sn_1", name="sn_1", machine_id="m_1", template_id="base",
        template_version="1", disk_gib=1, size_bytes=5,
        state=t.SnapshotState.READY, created_at=EPOCH,
    )  # fmt: skip
    await rig.store.write(lambda tx: [tx.insert_machine(machine)])
    await rig.store.write(lambda tx: [tx.insert_snapshot(snapshot)])
    await rig.tick()
    assert rig.reconciler.gone == set() and rig.machine().state is S.STOPPED
    engine.warnings.append(WARNED)
    for _ in range(2):
        with pytest.raises(base.RuntimeUnavailable, match="in part"):
            await rig.tick()
    assert rig.reconciler.gone == set()
    assert rig.machine().state is S.STOPPED and rig.machine().last_error_code is None
    engine.warnings.clear()
    await runtime.remove_snapshot("sn_1")
    await rig.tick()
    assert rig.reconciler.gone == {"sn_1"}
    rig.store.close()
