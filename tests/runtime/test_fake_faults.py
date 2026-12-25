import asyncio

import pytest

from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base
from hostbox.runtime.fake import Crashed, FakeHost, FakeRuntime


@pytest.fixture
def runtime():
    return FakeRuntime(Capabilities(True, False, False, False, 0), "ours")


@pytest.fixture
def neighbours(runtime):
    host, caps = FakeHost(), runtime.capabilities()
    return FakeRuntime(caps, "ours", host), FakeRuntime(caps, "theirs", host), host


def instance_spec(runtime, instance, machine):
    install, network = runtime.install_id, base.NoNetwork()
    return base.InstanceSpec(
        instance, machine, install, "run-1", "sha256:b", 1, 256, network, {}, False
    )


def test_fail_next_stops_one_call_before_its_effect(runtime):
    runtime.faults.fail_next.add("ensure_disk")
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.ensure_disk("m-a", 1, None))
    assert asyncio.run(runtime.list_disks()) == []

    asyncio.run(runtime.ensure_disk("m-a", 1, None))
    assert asyncio.run(runtime.list_disks()) == [base.DiskInfo("m-a", 2**30)]


def test_crash_after_keeps_the_effect_and_loses_the_return(runtime):
    runtime.faults.crash_after.add("ensure_disk")
    with pytest.raises(Crashed):
        asyncio.run(runtime.ensure_disk("m-a", 1, None))
    assert asyncio.run(runtime.list_disks()) == [base.DiskInfo("m-a", 2**30)]


def test_unavailable_holds_for_every_call_until_cleared(runtime):
    runtime.faults.unavailable = "engine down"
    for call in (runtime.list_disks, runtime.list_disks, runtime.list_foreign):
        with pytest.raises(base.RuntimeUnavailable):
            asyncio.run(call())

    runtime.faults.unavailable = None
    assert asyncio.run(runtime.list_disks()) == []


def test_the_call_log_keeps_what_each_call_received(runtime):
    spec = instance_spec(runtime, "i-a", "m-a")
    asyncio.run(runtime.ensure_disk("m-a", 1, None))
    asyncio.run(runtime.ensure_instance(spec))
    asyncio.run(runtime.destroy_instance("i-a", grace_seconds=7))
    asyncio.run(runtime.destroy_instance("i-a"))
    runtime.faults.unavailable = "engine down"
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.destroy_instance("i-a", 10))

    assert runtime.calls == [
        ("ensure_disk", {"machine_id": "m-a", "size_gib": 1, "source": None}),
        ("ensure_instance", {"spec": spec}),
        ("destroy_instance", {"instance_id": "i-a", "grace_seconds": 7}),
        ("destroy_instance", {"instance_id": "i-a", "grace_seconds": 0}),
        ("destroy_instance", {"instance_id": "i-a", "grace_seconds": 10}),
    ]


def test_suspend_refuses_an_image_that_landed_after_the_start(neighbours):
    ours, theirs, host = neighbours
    asyncio.run(theirs.ensure_disk("m-a", 1, None))
    asyncio.run(theirs.ensure_instance(instance_spec(theirs, "i-theirs", "m-a")))
    asyncio.run(theirs.suspend_instance("i-theirs"))
    image = host.images.pop("m-a")
    asyncio.run(theirs.destroy_instance("i-theirs"))
    asyncio.run(theirs.remove_disk("m-a"))
    asyncio.run(ours.ensure_disk("m-a", 1, None))
    asyncio.run(ours.ensure_instance(instance_spec(ours, "i-ours", "m-a")))
    host.images["m-a"] = image

    with pytest.raises(base.DiskBusy):
        asyncio.run(ours.suspend_instance("i-ours"))
    assert asyncio.run(theirs.list_images()) == [base.ImageInfo("m-a", "run-1", 2**28)]


def test_an_instance_id_held_by_another_install_is_refused(neighbours):
    ours, theirs, _ = neighbours
    asyncio.run(theirs.ensure_disk("m-theirs", 1, None))
    asyncio.run(ours.ensure_disk("m-ours", 1, None))
    asyncio.run(theirs.ensure_instance(instance_spec(theirs, "i-a", "m-theirs")))
    with pytest.raises(base.DiskBusy):
        asyncio.run(ours.ensure_instance(instance_spec(ours, "i-a", "m-ours")))


def test_a_state_dir_outlives_the_process(tmp_path):
    async def scenario():
        caps = Capabilities(True, False, False, False, 0)
        first = FakeRuntime(caps, "ours", state_dir=tmp_path / "fake")
        await first.ensure_disk("m_1", 1, None)
        await first.ensure_instance(instance_spec(first, "i_1", "m_1"))
        again = FakeRuntime(caps, "ours", state_dir=tmp_path / "fake")
        assert [d.machine_id for d in await again.list_disks()] == ["m_1"]
        assert [i.instance_id for i in await again.list_instances()] == ["i_1"]

    asyncio.run(scenario())
