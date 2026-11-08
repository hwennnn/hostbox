import asyncio
from dataclasses import replace

import pytest
from rig import EPOCH, ROOMY, Rig, bounded

from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.errors import OperationErrorCode as OpError
from hostbox.domain.lifecycle import withdraw
from hostbox.domain.types import DesiredState
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationType as T
from hostbox.runtime.base import DiskBusy, ExecSpec, InstanceStatus, RuntimeUnavailable
from hostbox.runtime.fake import COUNTER, Crashed

GUEST = ExecSpec(["bash", "-lc", COUNTER], "/data", {}, None, "agent", 60)


class OnCall(list):
    def __init__(self, nth, action):
        self.left, self.action = nth, action

    def append(self, call):
        super().append(call)
        self.left -= 1
        if self.left == 0:
            self.action()


class OverlapCounter:
    def __init__(self, runtime):
        self.runtime, self.busy, self.overlaps = runtime, False, 0
        self.capabilities = runtime.capabilities

    def __getattr__(self, name):
        async def call(*args):
            self.overlaps += self.busy
            self.busy = True
            await asyncio.sleep(0)
            result = await getattr(self.runtime, name)(*args)
            self.busy = False
            return result

        return call


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


def calls(rig, method):
    return [args for name, args in rig.runtime.calls if name == method]


async def blind():
    await asyncio.sleep(0)
    raise RuntimeUnavailable("no listing")


async def crash_during(rig, kind, **options):
    with pytest.raises(Crashed):
        await rig.play(kind, **options)


async def reboot_and_finish(rig):
    rig.reboot()
    await rig.converger.settle()
    await rig.check_rules()


def counter_lines(rig):
    return rig.host.disks["m_1"].files.get("/data/count", b"")


@bounded
async def test_slot_row_is_committed_before_the_instance(tmp_path):
    rig = Rig(tmp_path / "hostbox.sqlite3", budget=replace(ROOMY, max_instances=1))
    rig.runtime.faults.crash_after.add("ensure_instance")
    await crash_during(rig, T.CREATE)
    [guest] = await rig.runtime.list_instances()
    assert [slot.instance_id for slot in rig.slots()] == [guest.instance_id]

    rig.restart()
    rig.ask(T.CREATE, "m_2")
    await rig.until(lambda: rig.operation().phase == "waiting_for_slot")
    assert rig.machine("m_2").state is S.STARTING
    assert len(calls(rig, "ensure_instance")) == 1
    assert rig.operation().state is OpState.QUEUED
    await rig.check_rules()

    await rig.play(T.STOP)
    assert rig.machine("m_2").state is S.RUNNING
    await rig.check_rules()


@bounded
async def test_stale_reaper_write_stops_nothing(rig):
    await rig.play(T.CREATE)
    looked_at = rig.machine()
    rig.reboot()
    await rig.tick()
    await rig.play(T.START)

    with rig.store.transaction() as tx:
        assert tx.write_machine(replace(looked_at, state=S.STOPPING)) is None
    assert rig.machine().state is S.RUNNING
    assert calls(rig, "destroy_instance") == []
    await rig.check_rules()


@bounded
async def test_a_guest_that_ran_is_never_restored_again(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    rig.runtime.faults.crash_after.add("ensure_instance")
    await crash_during(rig, T.RESUME)
    assert await rig.runtime.list_images() == []

    await reboot_and_finish(rig)
    assert rig.machine().state is S.STOPPED
    assert rig.machine().last_error_code is Why.IMAGE_MISSING
    assert rig.operation().error_code is OpError.RESUME_FAILED
    restores = [a["spec"].restore for a in calls(rig, "ensure_instance")]
    assert restores == [False, True]


@bounded
async def test_second_suspend_saves_a_new_image(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    await rig.play(T.RESUME)
    [guest] = await rig.runtime.list_instances()
    touch = replace(GUEST, argv=["touch", "/tmp/second-run"])
    await rig.runtime.exec(guest.instance_id, touch)
    await rig.play(T.SUSPEND)
    assert len(calls(rig, "suspend_instance")) == 2
    assert "/tmp/second-run" in rig.host.images["m_1"].memory.tmp
    await rig.check_rules()


@pytest.mark.parametrize(
    "stop, end, reason",
    [("load", S.RUNNING, None), ("removal", S.STOPPED, Why.IMAGE_MISSING)],
)
@bounded
async def test_restored_guest_never_runs_beside_its_image(rig, stop, end, reason):
    await rig.play(T.CREATE)
    [guest] = await rig.runtime.list_instances()
    await rig.runtime.exec(guest.instance_id, GUEST)
    await rig.runtime.exec(guest.instance_id, GUEST)
    await rig.play(T.SUSPEND)
    written = counter_lines(rig)
    assert written
    rig.runtime.faults.stop_restore = stop
    await crash_during(rig, T.RESUME)
    assert counter_lines(rig) == written
    await rig.check_rules()

    await reboot_and_finish(rig)
    assert (rig.machine().state, rig.machine().last_error_code) == (end, reason)
    assert await rig.runtime.list_images() == []
    assert (counter_lines(rig) != written) is (end is S.RUNNING)


@bounded
async def test_unreachable_runtime_keeps_the_slot_until_destroy_is_confirmed(rig):
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    faults = rig.runtime.faults
    rig.runtime.calls = OnCall(8, lambda: setattr(faults, "unavailable", "engine down"))
    rig.ask(T.START)
    await rig.until(lambda: sum(rig.clock.naps) >= 119)
    assert rig.machine().state is S.STARTING
    await rig.until(lambda: sum(rig.clock.naps) >= 1200)
    assert rig.machine().state is S.STOPPING
    assert rig.operation().state == "running"
    assert len(rig.slots()) == 1
    assert max(rig.clock.naps) == 30
    destroys = calls(rig, "destroy_instance")
    assert len(destroys) > 5
    assert {a["grace_seconds"] for a in destroys} == {0}
    rig.runtime.faults.unavailable = None
    await rig.converger.settle()
    assert rig.machine().state is S.STOPPED
    assert rig.machine().last_error_code is Why.START_FAILED
    assert rig.operation().error_code is OpError.START_FAILED
    assert rig.slots() == []
    await rig.check_rules()


@bounded
async def test_stop_grace_survives_a_restart(rig):
    await rig.play(T.CREATE)
    rig.runtime.faults.unavailable = "engine down"
    rig.ask(T.STOP, grace_seconds=7)
    await rig.until(lambda: calls(rig, "destroy_instance"))
    rig.restart()
    rig.runtime.faults.unavailable = None
    await rig.converger.settle()
    assert rig.machine().state is S.STOPPED
    graces = [a["grace_seconds"] for a in calls(rig, "destroy_instance")]
    assert len(graces) >= 2 and set(graces) == {7}


@bounded
async def test_missing_disk_gives_up_without_a_retry(rig):
    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    await rig.runtime.remove_disk("m_1")
    await rig.play(T.START)
    assert len(calls(rig, "ensure_instance")) == 1
    assert rig.machine().state is S.STOPPED
    assert rig.operation().error_code is OpError.START_FAILED
    assert rig.slots() == []
    assert rig.clock.naps == []


@pytest.mark.parametrize(
    "before, kind, held, end, reason",
    [
        ([], T.CREATE, S.CREATING, S.ERROR, Why.DISK_MISSING),
        ([T.CREATE], T.DELETE, S.DELETING, S.DELETED, None),
        ([T.CREATE, T.SUSPEND], T.RESUME, S.STOPPING, S.STOPPED, Why.RESUME_FAILED),
    ],
)
@bounded
async def test_an_outage_never_lands_at_rest(rig, before, kind, held, end, reason):
    for step in before:
        await rig.play(step)
    rig.runtime.faults.unavailable = "engine down"
    rig.ask(kind)
    await rig.until(lambda: sum(rig.clock.naps) >= 360)
    assert rig.machine().state is held
    rig.runtime.faults.unavailable = None
    await rig.converger.settle()
    assert (rig.machine().state, rig.machine().last_error_code) == (end, reason)
    await rig.check_rules()


@bounded
async def test_a_withdrawn_resume_keeps_its_image_through_an_outage(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    read = replace(rig.machine(), state=S.RESUMING)
    row, operation = withdraw(read, operation_id="op_w", now=EPOCH)
    with rig.store.transaction() as tx:
        assert tx.write_machine(replace(row, revision=read.revision))
        tx.insert_operation(operation)
    rig.operations.append("op_w")
    rig.runtime.faults.unavailable = "engine down"
    rig.converger.kick("m_1")
    await rig.until(lambda: sum(rig.clock.naps) >= 360)
    assert rig.machine().state is S.SUSPENDING
    rig.runtime.faults.unavailable = None
    await rig.converger.settle()
    assert rig.machine().state is S.SUSPENDED and "m_1" in rig.host.images
    await rig.check_rules()


@bounded
async def test_an_image_lost_during_the_launch_ends_the_resume(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    rig.runtime.calls = OnCall(7, rig.host.images.clear)
    await rig.play(T.RESUME)
    assert rig.runtime.calls[6][0] == "ensure_instance"
    assert rig.machine().state is S.STOPPED
    assert rig.machine().last_error_code is Why.IMAGE_MISSING
    assert rig.operation().error_code is OpError.RESUME_FAILED


@bounded
async def test_an_image_lost_while_blind_backs_off_until_the_listing_returns(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    rig.host.images.clear()
    rig.runtime.list_images = blind
    rig.ask(T.RESUME)
    await rig.until(lambda: len(rig.clock.naps) >= 3)
    assert rig.clock.naps[:3] == [1, 2, 4]
    assert sum(a["spec"].restore for a in calls(rig, "ensure_instance")) == 2
    del rig.runtime.list_images
    await rig.converger.settle()
    assert rig.machine().state is S.STOPPED
    assert rig.machine().last_error_code is Why.IMAGE_MISSING
    await rig.check_rules()


@bounded
async def test_a_launch_that_never_gets_ready_gives_up(rig):
    async def exited(spec):
        await asyncio.sleep(0)
        ids = spec.instance_id, spec.machine_id
        return InstanceStatus(*ids, "exited", "exited", EPOCH)

    await rig.play(T.CREATE, want=DesiredState.STOPPED)
    rig.runtime.ensure_instance = exited
    await rig.play(T.START)
    assert sum(rig.clock.naps) >= 120
    assert rig.machine().state is S.STOPPED
    assert rig.operation().error_code is OpError.START_FAILED
    assert rig.slots() == []
    await rig.check_rules()


@bounded
async def test_a_busy_disk_backs_off_until_it_is_free(rig):
    remove_disk, refusals = rig.runtime.remove_disk, [DiskBusy("m_1")] * 3

    async def busy(machine_id):
        await asyncio.sleep(0)
        if refusals:
            raise refusals.pop()
        await remove_disk(machine_id)

    await rig.play(T.CREATE)
    rig.runtime.remove_disk = busy
    await rig.play(T.DELETE)
    assert rig.clock.naps == [1, 2, 4]
    assert rig.machine().state is S.DELETED
    await rig.check_rules()


@bounded
async def test_calls_for_one_machine_never_overlap(rig):
    rig.runtime = OverlapCounter(rig.runtime)
    rig.build()
    rig.ask(T.CREATE)
    await rig.until(lambda: rig.runtime.busy)
    rig.ask(T.DELETE)
    await rig.converger.settle()
    assert rig.machine().state is S.DELETED
    assert rig.runtime.overlaps == 0


@bounded
async def test_a_call_that_works_while_blind_still_backs_off(rig):
    await rig.play(T.CREATE)
    rig.runtime.list_disks = blind
    rig.ask(T.STOP)
    await rig.until(lambda: sum(rig.clock.naps) >= 60)


@pytest.mark.parametrize("nth", range(1, 18))
@bounded
async def test_a_delete_at_any_call_stops_what_was_planned(rig, nth):
    rig.runtime.calls = OnCall(nth, lambda: rig.ask(T.DELETE))
    await rig.play(T.CREATE)
    assert "ensure_instance" not in {c[0] for c in rig.runtime.calls[nth:]}
    assert rig.machine().state is S.DELETED


@pytest.mark.parametrize("nth", range(1, 18))
@bounded
async def test_a_row_write_at_any_call_is_never_overwritten(rig, nth):
    def rename():
        with rig.store.transaction() as tx:
            tx.write_machine(replace(tx.machine("m_1"), name="renamed"))

    rig.runtime.calls = OnCall(nth, rename)
    await rig.play(T.CREATE)
    assert (rig.machine().name, rig.machine().state) == ("renamed", S.RUNNING)


@bounded
async def test_a_released_slot_wakes_the_queue_without_a_poll(tmp_path):
    rig = Rig(tmp_path / "hostbox.sqlite3", budget=replace(ROOMY, max_instances=1))
    await rig.play(T.CREATE)
    await rig.play(T.CREATE, "m_2")
    assert rig.operation().phase == "waiting_for_slot"
    assert rig.machine("m_2").run_started_at is None
    await rig.play(T.STOP)
    assert rig.machine("m_2").state is S.RUNNING
    assert rig.machine("m_2").run_started_at is not None
    assert rig.clock.naps == []
    await rig.check_rules()
