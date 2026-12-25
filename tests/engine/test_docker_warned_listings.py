import asyncio

import pytest
from rig import EPOCH, ROW, Rig, bounded
from test_docker_disk_faults import Copier, HelperEngine, uid_of
from test_docker_pool_orphans import Pool

from hostbox.domain import types as t
from hostbox.domain.errors import OperationErrorCode
from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import ATTEMPT_SECONDS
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


@bounded
async def test_a_create_refused_by_a_listing_in_part_fails_retryable_without_the_words(
    tmp_path, caplog,
):
    """The engine's words can name the host's paths and other installs' volumes, so
    they go to hostboxd's log, which the owner reads, and to no answer."""
    engine = HelperEngine()
    runtime = Copier(engine, Pool(tmp_path))
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    engine.warnings.append(WARNED)
    with pytest.raises(base.RuntimeUnavailable) as refused:
        await rig.tick()
    assert "in part" in refused.value.reason and WARNED not in refused.value.reason
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    failed, machine = rig.operation(), rig.machine()
    assert failed.state is t.OperationState.FAILED and machine.state is S.ERROR
    assert failed.error_code is OperationErrorCode.HOST_UNAVAILABLE
    assert failed.error_code.retryable
    assert "listed volumes in part" in failed.error_message
    assert WARNED not in failed.error_message + machine.last_error_message
    assert WARNED in caplog.text
    assert engine.volumes == {} and runtime.held_uids == set()
    engine.warnings.clear()
    await rig.play(T.CREATE, id="m_2", want=DesiredState.STOPPED)
    assert rig.machine("m_2").state is S.STOPPED
    rig.store.close()


@bounded
async def test_a_create_refused_without_a_pool_makes_no_layer_first(tmp_path):
    engine = HelperEngine()
    engine.warnings.append(WARNED)
    with pytest.raises(base.ListedInPart):
        await Copier(engine).ensure_disk("m_1", 1, None)
    assert engine.volumes == {}


@bounded
async def test_a_create_whose_disk_was_made_fails_on_no_partial_listing(tmp_path):
    """A disk made before the listing went partial is the engine's to show: the
    create waits for a whole listing rather than end as if it made nothing."""
    engine = HelperEngine()
    runtime = Copier(engine, Pool(tmp_path))
    make = runtime.ensure_disk

    async def made_then_warned(*args):
        await make(*args)
        engine.warnings[:] = [WARNED]

    runtime.ensure_disk = made_then_warned
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    rig.ask(T.CREATE, want=DesiredState.STOPPED)
    ended = (t.OperationState.SUCCEEDED, t.OperationState.FAILED)
    waited = lambda: sum(rig.clock.naps) > 2 * ATTEMPT_SECONDS  # noqa: E731
    await rig.until(lambda: waited() or rig.operation().state in ended)
    assert rig.operation().state is t.OperationState.RUNNING
    assert rig.machine().state is S.CREATING
    engine.warnings.clear()
    await rig.converger.settle()
    assert rig.operation().error_code is not OperationErrorCode.HOST_UNAVAILABLE
    assert rig.machine().state is S.STOPPED and "hostbox-disk-m_1" in engine.volumes
    rig.store.close()


@bounded
async def test_a_create_a_restart_cut_short_fails_on_no_partial_listing(tmp_path):
    """What a create made before hostboxd stopped is unknown to the next one."""
    engine = HelperEngine()
    runtime = Copier(engine, Pool(tmp_path))
    make, cut = runtime.pool.make, asyncio.Event()

    async def made_then_cut(*args):
        await make(*args)
        cut.set()
        await asyncio.Event().wait()

    runtime.pool.make = made_then_cut
    rig = Rig(tmp_path / "state.db", runtime_of=lambda _: runtime)
    rig.ask(T.CREATE, want=DesiredState.STOPPED)
    await cut.wait()
    runtime.pool.make = make
    engine.warnings.append(WARNED)
    rig.restart()
    ended = (t.OperationState.SUCCEEDED, t.OperationState.FAILED)
    waited = lambda: sum(rig.clock.naps) > 2 * ATTEMPT_SECONDS  # noqa: E731
    await rig.until(lambda: waited() or rig.operation().state in ended)
    assert rig.operation().state is t.OperationState.RUNNING
    assert (tmp_path / "disks" / "m_1").exists()
    rig.converger.cancel()
    rig.store.close()
