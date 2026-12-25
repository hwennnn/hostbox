from dataclasses import replace

import pytest
from rig import Rig, bounded

from hostbox.domain import types as t
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import ATTEMPT_SECONDS
from hostbox.runtime import base


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


async def running_with_hosts(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    with rig.store.transaction() as tx:
        row = tx.machine("m_1")
        allow = dict(egress_mode=t.EgressMode.ALLOWLIST, egress_hosts=("pypi.org",))
        assert tx.write_machine(replace(row, **allow))
    await rig.play(T.START)
    return rig.machine()


@bounded
@pytest.mark.parametrize("lost", ["removed", "exited"])
async def test_an_egress_change_never_brings_back_a_guest_lost_after_it_looked(
    rig, lost
):
    machine = await running_with_hosts(rig)
    listed = rig.runtime.list_images

    async def lose_it_after_the_last_look():
        found = await listed()
        rig.runtime.list_images = listed
        if lost == "removed":
            await rig.runtime.destroy_instance(machine.instance_id)
        else:
            rig.runtime.die(machine.instance_id)
        return found

    rig.runtime.list_images = lose_it_after_the_last_look
    await rig.play(T.UPDATE_EGRESS)
    assert (rig.operation().state, rig.operation().error_code) == (
        "failed", "egress_failed"
    )  # fmt: skip
    phases = [i.status.phase for i in rig.host.instances.values()]
    assert phases == ([] if lost == "removed" else ["exited"])
    await rig.tick()
    rested = rig.machine()
    assert (rested.state, rested.last_error_code) == (S.STOPPED, "instance_lost")
    assert rig.host.instances == {}


@bounded
async def test_an_egress_change_ends_at_its_deadline_while_the_runtime_is_unlisted(
    rig,
):
    machine = await running_with_hosts(rig)

    async def unavailable():
        raise base.RuntimeUnavailable("the engine does not answer")

    rig.runtime.list_instances = unavailable
    rig.ask(T.UPDATE_EGRESS)
    done = ("succeeded", "failed")
    await rig.until(lambda: rig.operation().state in done or sum(rig.clock.naps) > 600)
    assert (rig.operation().state, rig.operation().error_code) == (
        "failed", "egress_failed"
    )  # fmt: skip
    assert ATTEMPT_SECONDS <= sum(rig.clock.naps) <= ATTEMPT_SECONDS + 30
    rested = rig.machine()
    assert (rested.state, rested.instance_id) == (S.RUNNING, machine.instance_id)
    assert rested.last_error_code is None


@bounded
async def test_a_runtime_that_cannot_change_egress_ends_the_change_at_once(rig):
    machine = await running_with_hosts(rig)

    async def refused(instance_id, network):
        raise base.Unsupported("egress")

    rig.runtime.update_egress = refused
    await rig.play(T.UPDATE_EGRESS)
    assert (rig.operation().state, rig.operation().error_code) == (
        "failed", "egress_failed"
    )  # fmt: skip
    assert sum(rig.clock.naps) == 0
    rested = rig.machine()
    assert (rested.state, rested.instance_id) == (S.RUNNING, machine.instance_id)
