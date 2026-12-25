import pytest
from rig import EPOCH, Rig, bounded

from hostbox.domain import types as t
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import OperationType as T
from hostbox.runtime import base


async def _before(rig, kind):
    """Brings m_1 to where `kind` starts from."""
    if kind is T.CREATE:
        return
    await rig.play(T.CREATE, want=Want.STOPPED if kind in STOPPED else Want.RUNNING)
    if kind is T.RESUME:
        await rig.play(T.SUSPEND)


async def _play(rig, kind):
    if kind is not T.SNAPSHOT:
        return await rig.play(kind)
    rig.ask(T.SNAPSHOT)
    id = f"sn_{rig.operations[-1][3:]}"
    row = t.Snapshot(
        id=id, name="saved", machine_id="m_1", template_id="base", template_version="1",
        disk_gib=1, size_bytes=0, state=t.SnapshotState.SAVING, created_at=EPOCH,
    )  # fmt: skip
    with rig.store.transaction() as tx:
        tx.insert_snapshot(row)
    await rig.converger.settle()


STOPPED = {T.START, T.SNAPSHOT}
KINDS = [T.CREATE, T.START, T.STOP, T.SUSPEND, T.RESUME, T.DELETE, T.SNAPSHOT]


async def _ending(path, kind, hiccup):
    rig = Rig(path)
    await _before(rig, kind)
    listed, calls = rig.runtime.list_disks, []

    async def once():
        calls.append(None)
        if hiccup and len(calls) == 1:
            raise base.ListedInPart("the engine listed volumes in part", said="x")
        return await listed()

    rig.runtime.list_disks = once
    await _play(rig, kind)
    op, machine = rig.operation(), rig.machine()
    rig.store.close()
    return op.state, op.error_code, machine.state, machine.last_error_code


@pytest.mark.parametrize("kind", KINDS, ids=lambda kind: kind.value)
@bounded
async def test_a_listing_in_part_that_recovers_ends_as_without_it(tmp_path, kind):
    whole = await _ending(tmp_path / "whole.db", kind, hiccup=False)
    assert whole[0] is t.OperationState.SUCCEEDED
    assert await _ending(tmp_path / "hiccup.db", kind, hiccup=True) == whole
