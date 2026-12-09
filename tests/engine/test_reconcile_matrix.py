import asyncio
import socket
import threading
import tracemalloc
from dataclasses import replace

import pytest
from rig import EPOCH, ROOMY, Rig, bounded

from hostbox.domain import types as t
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.runtime import agent_client as wire
from hostbox.runtime import base
from hostbox.runtime.fake import FakeRuntime, _finished
from hostbox.runtime.firecracker import _Exec


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "hostbox.sqlite3")


def calls(rig, name):
    return [args for called, args in rig.runtime.calls if called == name]


def spec(rig, machine_id, instance_id):
    return base.InstanceSpec(
        instance_id, machine_id, rig.store.meta.install_id, "run", "sha256:b", 1, 512,
        base.NoNetwork(), {}, False,
    )  # fmt: skip


async def stray_instance(rig, machine_id="m_gone", instance_id="i_stray"):
    await rig.runtime.ensure_disk(machine_id, 1, None)
    await rig.runtime.ensure_instance(spec(rig, machine_id, instance_id))


async def in_state(rig, state):
    await rig.play(T.CREATE, want=Want.STOPPED if state is S.STOPPED else Want.RUNNING)
    if state is S.SUSPENDED:
        await rig.play(T.SUSPEND)
    assert rig.machine().state is state


def hold_a_slot(rig, machine_id="m_1", instance_id="i_stray"):
    slot = t.Slot(
        machine_id=machine_id, instance_id=instance_id, vcpus=1, mem_mib=512,
        acquired_at=EPOCH,
    )  # fmt: skip
    with rig.store.transaction() as tx:
        assert tx.acquire_slot(slot, ROOMY)


def events(rig):
    with rig.store.transaction() as tx:
        return [e for e in tx.events_after(0, 100) if e.kind != "machine_state"]


@bounded
async def test_lost_instance_stops_the_machine_and_nothing_restarts_it(rig):
    await rig.play(T.CREATE)
    launches = len(calls(rig, "ensure_instance"))
    rig.runtime.lose_every_instance()
    await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.last_error_code) == (S.STOPPED, Why.INSTANCE_LOST)
    assert machine.desired_state is Want.STOPPED
    assert rig.slots() == []
    await rig.tick()
    assert len(calls(rig, "ensure_instance")) == launches
    await rig.check_rules()


@bounded
async def test_a_reboot_stops_every_running_machine_and_keeps_its_disk(rig):
    await rig.play(T.CREATE)
    await rig.play(T.CREATE, "m_2", want=Want.STOPPED)
    rig.reboot()
    await rig.tick()
    assert rig.machine().state is S.STOPPED
    assert rig.machine("m_2").last_error_code is None
    assert {d.machine_id for d in await rig.runtime.list_disks()} == {"m_1", "m_2"}
    await rig.check_rules()


@bounded
async def test_exited_instance_is_destroyed_before_its_slot_is_released(rig):
    await rig.play(T.CREATE)
    held = rig.machine()
    rig.runtime.die(held.instance_id)
    rig.runtime.faults.fail_next.add("destroy_instance")
    await rig.tick()
    assert rig.machine() == held
    assert [s.instance_id for s in rig.slots()] == [held.instance_id]
    assert [i.phase for i in await rig.runtime.list_instances()] == ["exited"]

    await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.last_error_code) == (S.STOPPED, Why.INSTANCE_LOST)
    assert rig.slots() == [] and await rig.runtime.list_instances() == []
    await rig.check_rules()


@bounded
async def test_an_oom_kill_is_named(rig):
    await rig.play(T.CREATE)
    rig.runtime.die(rig.machine().instance_id, "oom")
    await rig.tick()
    assert rig.machine().last_error_code is Why.OOM_KILLED


@bounded
async def test_instance_no_slot_names_is_destroyed_and_counted(rig):
    await stray_instance(rig)
    report = await rig.tick()
    assert await rig.runtime.list_instances() == []
    assert report["orphans"]["instances"] == ["i_stray"]
    counted = rig.converger.metrics.registry.get_sample_value
    assert counted("hostbox_orphan_instances_total") == 1
    assert [e.kind for e in events(rig)] == ["orphan_instance", "orphan_disk"]
    assert [d.machine_id for d in await rig.runtime.list_disks()] == ["m_gone"]


@bounded
async def test_instance_launched_during_the_listing_lives(rig):
    real = rig.runtime.list_instances

    async def launch_then_list():
        rig.runtime.list_instances = real
        await rig.play(T.CREATE)
        return await real()

    rig.runtime.list_instances = launch_then_list
    await rig.tick()
    assert rig.machine().state is S.RUNNING
    assert calls(rig, "destroy_instance") == []
    await rig.check_rules()


@bounded
async def test_instance_that_rises_after_the_listing_is_not_lost(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    real = rig.runtime.list_instances

    async def list_then_start():
        rig.runtime.list_instances = real
        listed = await real()
        await rig.play(T.START)
        return listed

    rig.runtime.list_instances = list_then_start
    await rig.tick()
    assert rig.machine().state is S.RUNNING
    assert rig.machine().last_error_code is None
    await rig.check_rules()


@bounded
@pytest.mark.parametrize("state", [S.RUNNING, S.STOPPED, S.SUSPENDED])
async def test_missing_disk_ends_in_error(rig, state):
    await in_state(rig, state)
    del rig.host.disks["m_1"]
    rig.host.images.pop("m_1", None)
    await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.last_error_code) == (S.ERROR, Why.DISK_MISSING)
    assert "removing unused Docker volumes" in machine.last_error_message
    assert rig.slots() == [] and await rig.runtime.list_instances() == []


@bounded
@pytest.mark.parametrize("state", [S.RUNNING, S.STOPPED])
async def test_a_disk_listed_again_returns_its_machine_to_stopped(rig, state):
    await in_state(rig, state)
    disk = rig.host.disks.pop("m_1")
    disk.files["/data/kept"] = b"mine"
    await rig.tick()
    assert rig.machine().state is S.ERROR
    launches = len(calls(rig, "ensure_instance"))
    rig.host.disks["m_1"] = disk
    report = await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.desired_state) == (S.STOPPED, Want.STOPPED)
    assert machine.last_error_code is None
    assert report["repairs"] == [{"machineId": "m_1", "repair": "disk_found"}]
    found = [e for e in events(rig) if e.kind == "disk_found"]
    assert [(e.machine_id, e.data) for e in found] == [("m_1", {})]
    assert (await rig.tick())["repairs"] == []
    assert len(calls(rig, "ensure_instance")) == launches
    await rig.check_rules()
    await rig.play(T.START)
    assert rig.machine().state is S.RUNNING
    assert rig.host.disks["m_1"].files["/data/kept"] == b"mine"


@bounded
async def test_a_suspended_machine_whose_disk_comes_back_keeps_its_memory(rig):
    await in_state(rig, S.SUSPENDED)
    image = rig.host.images["m_1"]
    disk = rig.host.disks.pop("m_1")
    await rig.tick()
    assert rig.machine().last_error_code is Why.DISK_MISSING
    await rig.tick()
    assert rig.host.images["m_1"] == image
    rig.host.disks["m_1"] = disk
    assert (await rig.tick())["repairs"] == [
        {"machineId": "m_1", "repair": "disk_found"}
    ]
    machine = rig.machine()
    assert (machine.state, machine.desired_state) == (S.SUSPENDED, Want.SUSPENDED)
    assert machine.last_error_code is None
    await rig.check_rules()
    await rig.play(T.RESUME)
    assert rig.machine().state is S.RUNNING
    assert calls(rig, "remove_image") == []


@bounded
async def test_a_suspended_machine_back_without_its_image_is_stopped(rig):
    await in_state(rig, S.SUSPENDED)
    disk = rig.host.disks.pop("m_1")
    await rig.tick()
    del rig.host.images["m_1"]
    rig.host.disks["m_1"] = disk
    await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.last_error_code) == (S.STOPPED, None)
    await rig.check_rules()


@bounded
async def test_a_disk_that_stays_gone_keeps_its_machine_in_error(rig):
    await in_state(rig, S.STOPPED)
    del rig.host.disks["m_1"]
    await rig.tick()

    async def part_made():
        return [base.DiskInfo("m_1", 0, complete=False)]

    for listing in (rig.runtime.list_disks, part_made):
        rig.runtime.list_disks = listing
        assert (await rig.tick())["repairs"] == []
        machine = rig.machine()
        assert (machine.state, machine.last_error_code) == (S.ERROR, Why.DISK_MISSING)


@bounded
async def test_missing_disk_waits_for_its_instance_to_go(rig):
    await rig.play(T.CREATE)
    held = rig.machine()
    del rig.host.disks["m_1"]
    rig.runtime.faults.fail_next.add("destroy_instance")
    await rig.tick()
    assert rig.machine() == held and len(rig.slots()) == 1
    await rig.tick()
    assert rig.machine().state is S.ERROR and rig.slots() == []


@bounded
async def test_part_made_disk_counts_as_missing(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)

    async def part_made():
        return [base.DiskInfo("m_1", 0, complete=False)]

    rig.runtime.list_disks = part_made
    await rig.reconciler.tick()
    assert rig.machine().last_error_code is Why.DISK_MISSING


@bounded
async def test_deleted_tombstone_is_not_a_missing_disk(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await rig.play(T.DELETE)
    tombstone = rig.machine()
    assert tombstone.state is S.DELETED
    report = await rig.tick()
    assert rig.machine() == tombstone
    assert report["repairs"] == [] and events(rig) == []


@bounded
async def test_suspended_with_no_image_is_stopped(rig):
    await in_state(rig, S.SUSPENDED)
    del rig.host.images["m_1"]
    await rig.tick()
    machine = rig.machine()
    assert (machine.state, machine.last_error_code) == (S.STOPPED, Why.IMAGE_MISSING)
    await rig.check_rules()


@bounded
async def test_stray_slot_row_is_deleted_and_logged(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    hold_a_slot(rig)
    await rig.tick()
    assert rig.slots() == []
    (event,) = events(rig)
    assert (event.kind, event.machine_id) == ("invariant_repair", "m_1")
    await rig.check_rules()


@bounded
async def test_stray_slot_row_outlives_its_instance(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    hold_a_slot(rig, instance_id="i_held")
    await rig.runtime.ensure_instance(spec(rig, "m_1", "i_held"))
    rig.runtime.faults.fail_next.add("destroy_instance")
    await rig.tick()
    assert [s.instance_id for s in rig.slots()] == ["i_held"]
    await rig.tick()
    assert rig.slots() == [] and await rig.runtime.list_instances() == []


@bounded
async def test_machine_with_an_active_operation_is_skipped(rig):
    await rig.play(T.CREATE)
    rig.runtime.lose_every_instance()
    rig.ask(T.STOP)
    rig.converger.cancel()
    read = rig.machine()
    assert read.state is S.STOPPING
    report = await rig.reconciler.tick()
    assert report["repairs"] == [] and rig.machine() == read


@bounded
async def test_a_released_slot_goes_to_the_queue_at_once(tmp_path):
    rig = Rig(tmp_path / "hostbox.sqlite3", budget=replace(ROOMY, max_instances=1))
    await rig.play(T.CREATE)
    rig.ask(T.CREATE, "m_2")
    await rig.until(lambda: rig.operation().phase == "waiting_for_slot")
    rig.runtime.lose_every_instance()
    await rig.tick()
    assert rig.machine("m_2").state is S.RUNNING
    await rig.check_rules()


@bounded
async def test_a_failed_listing_repairs_nothing(rig):
    await rig.play(T.CREATE)
    held = rig.machine()
    rig.runtime.lose_every_instance()
    rig.runtime.faults.unavailable = "the engine is down"
    with pytest.raises(base.RuntimeUnavailable):
        await rig.reconciler.tick()
    assert rig.machine() == held and len(rig.slots()) == 1


@bounded
async def test_a_second_tick_finds_nothing_to_do(rig):
    await rig.play(T.CREATE)
    rig.runtime.lose_every_instance()
    await rig.tick()
    settled = rig.machine()
    report = await rig.tick()
    assert report["repairs"] == [] and rig.machine() == settled




@bounded
async def test_unknown_disk_is_reported_never_deleted(rig):
    await rig.runtime.ensure_disk("m_gone", 1, None)
    for _ in range(3):
        report = await rig.tick()
        assert report["orphans"]["disks"] == ["m_gone"]
    assert calls(rig, "remove_disk") == []
    assert [d.machine_id for d in await rig.runtime.list_disks()] == ["m_gone"]
    assert [e.kind for e in events(rig)] == ["orphan_disk"]


@bounded
async def test_disk_left_under_a_tombstone_is_an_orphan(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await rig.play(T.DELETE)
    await rig.runtime.ensure_disk("m_1", 1, None)
    assert (await rig.tick())["orphans"]["disks"] == ["m_1"]
    assert calls(rig, "remove_disk") == [{"machine_id": "m_1"}]


@bounded
async def test_disk_made_during_the_listing_is_no_orphan(rig):
    real = rig.runtime.list_instances

    async def create_then_list():
        rig.runtime.list_instances = real
        await rig.play(T.CREATE, want=Want.STOPPED)
        return await real()

    rig.runtime.list_instances = create_then_list
    assert (await rig.tick())["orphans"]["disks"] == []


@bounded
async def test_disk_of_a_machine_being_deleted_is_no_orphan(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    rig.ask(T.DELETE)
    rig.converger.cancel()
    assert (await rig.reconciler.tick())["orphans"]["disks"] == []


@bounded
async def test_stray_image_is_removed(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    image = rig.host.images["m_1"]
    await rig.play(T.RESUME)
    await rig.play(T.STOP)
    rig.host.images["m_1"] = rig.host.images["m_gone"] = image
    report = await rig.tick()
    assert await rig.runtime.list_images() == []
    assert {r["machineId"]: r["repair"] for r in report["repairs"]} == {
        "m_1": "image_removed", "m_gone": "image_removed",
    }  # fmt: skip
    await rig.check_rules()


async def resumes(rig):
    await rig.play(T.RESUME)
    assert (rig.machine().state, rig.operation().error_code) == (S.RUNNING, None)
    await rig.check_rules()


@bounded
async def test_a_suspend_during_a_tick_keeps_its_image(rig):
    await rig.play(T.CREATE)
    await stray_instance(rig)
    runtime = rig.runtime
    list_images, list_foreign = runtime.list_images, runtime.list_foreign
    destroy = runtime.destroy_instance

    async def images_of_a_suspend():
        runtime.list_images = list_images
        await rig.play(T.SUSPEND)
        return await list_images()

    async def resumed_after_the_listing():
        runtime.list_foreign = list_foreign
        await rig.play(T.RESUME)
        return await list_foreign()

    async def suspended_again(id, grace_seconds=0):
        await destroy(id, grace_seconds)
        if id == "i_stray":
            await rig.play(T.SUSPEND)

    runtime.list_images = images_of_a_suspend
    runtime.list_foreign = resumed_after_the_listing
    runtime.destroy_instance = suspended_again
    await rig.tick()
    assert rig.machine().state is S.SUSPENDED
    assert "m_1" in rig.host.images
    await resumes(rig)


@bounded
async def test_a_suspend_waits_for_a_stray_image_being_removed(rig):
    await rig.play(T.CREATE)
    await rig.play(T.SUSPEND)
    image = rig.host.images["m_1"]
    await rig.play(T.RESUME)
    rig.host.images["m_1"] = image
    removing, finish = asyncio.Event(), asyncio.Event()
    remove = rig.runtime.remove_image

    async def held(id):
        removing.set()
        await finish.wait()
        await remove(id)

    rig.runtime.remove_image = held
    tick = asyncio.create_task(rig.reconciler.tick())
    await removing.wait()
    rig.ask(T.SUSPEND)
    for _ in range(50):
        await asyncio.sleep(0)
    finish.set()
    await tick
    await rig.converger.settle()
    assert rig.machine().state is S.SUSPENDED
    assert "m_1" in rig.host.images
    await resumes(rig)


@bounded
async def test_a_suspended_machines_image_stays(rig):
    await in_state(rig, S.SUSPENDED)
    assert (await rig.tick())["repairs"] == []
    assert [i.machine_id for i in await rig.runtime.list_images()] == ["m_1"]
    await rig.check_rules()


@bounded
async def test_unknown_snapshot_is_reported_never_deleted(rig):
    await rig.runtime.plant_snapshot("sn_1")
    report = await rig.tick()
    assert report["orphans"]["snapshots"] == ["sn_1"]
    assert [s.snapshot_id for s in await rig.runtime.list_snapshots()] == ["sn_1"]
    assert calls(rig, "remove_snapshot") == []


@bounded
async def test_foreign_install_is_left_alone(rig):
    caps = rig.runtime.capabilities()
    theirs = FakeRuntime(caps, "theirs", rig.host)
    await theirs.ensure_disk("m_theirs", 1, None)
    await theirs.ensure_instance(
        replace(spec(rig, "m_theirs", "i_theirs"), install_id="theirs")
    )
    await theirs.plant_snapshot("sn_theirs")
    before = await theirs.list_instances(), await theirs.list_disks()

    report = await rig.tick()
    await rig.reconciler.gc(disks=True, snapshots=True)
    assert (await theirs.list_instances(), await theirs.list_disks()) == before
    assert [s.snapshot_id for s in await theirs.list_snapshots()] == ["sn_theirs"]
    assert {(f["kind"], f["name"], f["installId"]) for f in report["foreign"]} == {
        ("disk", "m_theirs", "theirs"), ("instance", "i_theirs", "theirs"),
        ("snapshot", "sn_theirs", "theirs"),
    }  # fmt: skip
    assert report["orphans"]["instances"] == report["orphans"]["disks"] == []
    destroyed = {args["instance_id"] for args in calls(rig, "destroy_instance")}
    assert "i_theirs" not in destroyed


@bounded
async def test_gc_removes_only_the_kind_it_is_told_to(rig):
    await rig.play(T.CREATE, want=Want.STOPPED)
    await rig.runtime.ensure_disk("m_gone", 1, None)
    await rig.runtime.plant_snapshot("sn_1")

    looked = await rig.reconciler.gc(disks=False, snapshots=False)
    assert looked["removed"] == {"disks": [], "snapshots": [], "templates": []}
    assert looked["orphans"] == {
        "disks": ["m_gone"], "snapshots": ["sn_1"], "templates": []
    }  # fmt: skip

    done = await rig.reconciler.gc(disks=True, snapshots=False)
    assert done["removed"] == {"disks": ["m_gone"], "snapshots": [], "templates": []}
    assert done["orphans"] == {"disks": [], "snapshots": ["sn_1"], "templates": []}
    assert [d.machine_id for d in await rig.runtime.list_disks()] == ["m_1"]

    done = await rig.reconciler.gc(disks=False, snapshots=True)
    assert done["removed"] == {"disks": [], "snapshots": ["sn_1"], "templates": []}
    assert [e.kind for e in events(rig)][-2:] == ["gc", "gc"]


@bounded
async def test_gc_keeps_a_disk_with_an_instance_on_it(rig):
    await stray_instance(rig)
    done = await rig.reconciler.gc(disks=True, snapshots=False)
    assert done["removed"]["disks"] == []
    assert done["orphans"]["disks"] == ["m_gone"]


@bounded
async def test_every_tick_renews_each_running_guests_lease_as_init(rig):
    await rig.play(T.CREATE)
    await rig.play(T.CREATE, "m_2", want=Want.STOPPED)
    await rig.tick()
    (args,) = calls(rig, "exec")
    assert args["instance_id"] == rig.machine().instance_id
    assert (args["spec"].argv, args["spec"].user) == (
        ["/usr/bin/touch", "/run/hostbox/lease"], "init",
    )  # fmt: skip
    assert len(calls(rig, "set_clocks")) == 1


@bounded
async def test_a_running_guest_listed_starting_keeps_its_lease_and_says_nothing(
    rig, caplog
):
    """As a Docker guest whose proxy image did not build: kept running, not ready."""
    await rig.play(T.CREATE)
    await rig.play(T.CREATE, "m_2", want=Want.STOPPED)
    id = rig.machine().instance_id
    instance = rig.runtime._host.instances[id]
    instance.status = replace(instance.status, phase="starting")
    await rig.tick()
    assert [args["instance_id"] for args in calls(rig, "exec")] == [id]
    assert rig.machine().state is S.RUNNING and lease_warnings(caplog) == []


@bounded
async def test_a_failed_touch_stops_no_repair(rig):
    await rig.play(T.CREATE)
    await rig.play(T.CREATE, "m_2")
    rig.runtime.die(rig.machine("m_2").instance_id)
    rig.runtime.faults.fail_next.add("exec")
    await rig.tick()
    assert rig.machine("m_2").state is S.STOPPED


@bounded
async def test_an_exited_guest_is_not_touched(rig):
    await rig.play(T.CREATE)
    rig.runtime.die(rig.machine().instance_id)
    await rig.tick()
    assert calls(rig, "exec") == []


def lease_warnings(caplog):
    return [r.getMessage() for r in caplog.records if "lease" in r.getMessage()]


@pytest.mark.parametrize("leaving", ["suspend_instance", "destroy_instance"])
@bounded
async def test_a_guest_that_leaves_ready_as_its_lease_renews_logs_nothing(
    rig, caplog, leaving
):
    await rig.play(T.CREATE)
    runtime, exec = rig.runtime, rig.runtime.exec

    async def racing(instance_id, spec):
        await getattr(runtime, leaving)(instance_id)
        return await exec(instance_id, spec)

    runtime.exec = racing
    await rig.tick()
    assert lease_warnings(caplog) == []


@bounded
async def test_a_running_guest_whose_lease_fails_warns_once_per_cause(rig, caplog):
    await rig.play(T.CREATE)
    runtime, exec, id = rig.runtime, rig.runtime.exec, rig.machine().instance_id
    said = b"touch: cannot touch '/run/hostbox/lease': No such file or directory\n"

    async def failing(instance_id, spec):
        return _finished(1, stderr=said)

    runtime.exec = failing
    for _ in range(3):
        await rig.tick()
    assert lease_warnings(caplog) == [
        f"{id}: renewing the lease exited 1: {said.decode().strip()}"
    ]
    runtime.exec = exec
    await rig.tick()
    runtime.faults.fail_next.add("exec")
    await rig.tick()
    runtime.exec = failing
    await rig.tick()
    assert lease_warnings(caplog)[1:] == [
        f"{id}: cannot renew the lease: fault plan failed exec",
        f"{id}: renewing the lease exited 1: {said.decode().strip()}",
    ]


@bounded
async def test_a_guest_that_floods_its_renewal_with_stderr_costs_the_host_little(
    rig, caplog
):
    await rig.play(T.CREATE)
    guest, host = socket.socketpair()
    flood = wire.frame(wire.STDERR, b"x" * wire.MAX_PAYLOAD)

    def send() -> None:
        for _ in range(64):
            guest.sendall(flood)
        guest.sendall(
            wire.frame(wire.STDERR, b" the end\n") + wire.frame(wire.EXIT, b"\1\0\0")
        )
        guest.close()

    async def flooded(instance_id, spec):
        reader, writer = await asyncio.open_unix_connection(sock=host)
        return _Exec(reader, writer, spec.timeout_seconds)

    rig.runtime.exec = flooded
    tracemalloc.start()
    threading.Thread(target=send).start()
    await rig.tick()
    assert tracemalloc.get_traced_memory()[1] < 8 * 2**20
    tracemalloc.stop()
    (said,) = lease_warnings(caplog)
    assert said.endswith("x the end") and len(said) < 400
