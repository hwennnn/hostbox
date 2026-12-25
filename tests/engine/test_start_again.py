from dataclasses import replace
from datetime import timedelta

import pytest
from rig import Rig, T, bounded

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.types import IdleAction
from hostbox.domain.types import MachineState as S
from hostbox.runtime.base import RuntimeUnavailable


async def opted_in(rig, *ids, **settings):
    for id in ids:
        await rig.play(T.CREATE, id)
        with rig.store.transaction() as tx:
            tx.write_machine(replace(tx.machine(id), start_on_boot=True, **settings))


def kinds(rig, id):
    with rig.store.transaction() as tx:
        return [(o.type, o.trigger) for o in tx.operation_page(id, None, None, 50)]


@pytest.mark.parametrize("settings", [
    {}, {"idle_action": IdleAction.NONE, "max_run_minutes": 1},
])  # fmt: skip
@bounded
async def test_a_deadline_the_old_run_passed_stops_nothing(tmp_path, settings):
    rig = Rig(tmp_path / "s.db")
    await opted_in(rig, "m_1", **settings)
    rig.runtime.lose_every_instance()
    rig.clock.at += timedelta(minutes=2)
    host = Host(budget=rig.budget)
    app = create_app(rig.store, rig.runtime, host, "hbo_t", now=rig.clock.now)
    async with app.router.lifespan_context(app):
        await app.state.reconciler.first_look.wait()
        await app.state.converger.settle()
        assert rig.machine().state is S.RUNNING
        assert kinds(rig, "m_1") == [("start", "reconciler"), ("create", "api")]


@bounded
async def test_a_machine_whose_cleanup_failed_once_still_starts_again(tmp_path):
    rig = Rig(tmp_path / "s.db")
    await opted_in(rig, "m_1", "m_2")
    for slot in rig.slots():
        rig.runtime.die(slot.instance_id)
    stuck, destroy = rig.machine("m_2").instance_id, rig.runtime.destroy_instance

    async def fails_once(id, grace_seconds=0):
        if id == stuck and not fails_once.done:
            fails_once.done = True
            raise RuntimeUnavailable("the engine is busy")
        await destroy(id, grace_seconds)

    fails_once.done, rig.runtime.destroy_instance = False, fails_once
    await rig.tick()
    assert [rig.machine(id).state for id in ("m_1", "m_2")] == [S.RUNNING, S.RUNNING]
    await rig.tick()
    assert rig.machine("m_2").state is S.RUNNING
    assert ("start", "reconciler") in kinds(rig, "m_2")


@pytest.mark.parametrize("change", ["off", "delete"])
@bounded
async def test_a_machine_changed_during_the_repairs_is_left_and_the_rest_start(
    tmp_path, change
):
    rig = Rig(tmp_path / "s.db")
    await opted_in(rig, "m_1", "m_2")
    for slot in rig.slots():
        rig.runtime.die(slot.instance_id)
    second, destroy = rig.machine("m_2").instance_id, rig.runtime.destroy_instance

    async def meanwhile(id, grace_seconds=0):
        if id == second and change == "off":
            with rig.store.transaction() as tx:
                tx.write_machine(replace(tx.machine("m_1"), start_on_boot=False))
        elif id == second:
            await rig.play(T.DELETE, "m_1")
        await destroy(id, grace_seconds)

    rig.runtime.destroy_instance = meanwhile
    await rig.tick()
    assert rig.machine("m_1").state is not S.RUNNING
    assert rig.machine("m_2").state is S.RUNNING
