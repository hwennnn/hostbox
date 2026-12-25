import asyncio

import pytest
from test_runtime_contract import once

from hostbox.runtime import base
from hostbox.runtime.docker import (
    HELPER,
    SNAPSHOT,
    SNAPSHOT_BYTES,
    disk_volumes,
    snapshot_volumes,
)
from hostbox.runtime.docker_socket import Engine

pytestmark = pytest.mark.docker
VOLUMES = disk_volumes("m-a")


class CutShort(Engine):
    def __init__(self, method, volume):
        super().__init__()
        self.cut = method, volume

    async def request(self, method, path, body=None, **options):
        named = path.endswith(self.cut[1]) or (body or {}).get("Name") == self.cut[1]
        if method == self.cut[0] and named:
            self.cut = None, ""
            raise base.RuntimeUnavailable(f"{method} {path} was cut short")
        return await super().request(method, path, body, **options)


class HelperStays(Engine):
    def __init__(self):
        super().__init__()
        self.made = False

    async def request(self, method, path, body=None, **options):
        self.made = self.made or path.startswith("/containers/create?name=copy-")
        if self.made and method == "DELETE" and path.startswith("/containers/copy-"):
            raise base.RuntimeUnavailable(f"{method} {path} was cut short")
        return await super().request(method, path, body, **options)


class RemovesAtStart(Engine):
    def __init__(self, remove):
        super().__init__()
        self.remove, self.refused = remove, 0

    async def request(self, method, path, body=None, **options):
        if path.startswith("/containers/copy-") and path.endswith("/start"):
            with pytest.raises(base.DiskBusy):
                await self.remove()
            self.refused += 1
        return await super().request(method, path, body, **options)


async def helpers(runtime):
    return await runtime._labelled("containers/json", f"{HELPER}={runtime.install_id}")


async def assert_not_launched(runtime):
    network = base.NoNetwork()
    spec = base.InstanceSpec(
        "i-a", "m-a", runtime.install_id, "run-1", runtime.digest, 1, 256, network, {},
        False,
    )  # fmt: skip
    with pytest.raises(base.DiskMissing):
        await runtime.ensure_instance(spec)
    assert await runtime.list_instances() == []
    return spec


@pytest.mark.parametrize("volume", VOLUMES)
def test_a_create_cut_short_finishes_and_launches(docker_runtimes, volume):
    async def run():
        runtime = docker_runtimes()
        runtime.engine = CutShort("POST", volume)
        with pytest.raises(base.RuntimeUnavailable):
            await runtime.ensure_disk("m-a", 1, None)
        spec = await assert_not_launched(runtime)
        await runtime.ensure_disk("m-a", 1, None)
        assert await runtime.list_disks() == [base.DiskInfo("m-a", 2**30)]
        assert (await runtime.ensure_instance(spec)).phase == "ready"
        await runtime.destroy_instance("i-a")
        await runtime.remove_disk("m-a")
        assert await runtime.list_disks() == []

    asyncio.run(run())


@pytest.mark.parametrize("volume", VOLUMES)
def test_a_removal_cut_short_stays_listed_until_retried(docker_runtimes, volume):
    async def run():
        runtime = docker_runtimes()
        await runtime.ensure_disk("m-a", 1, None)
        runtime.engine = CutShort("DELETE", volume)
        with pytest.raises(base.RuntimeUnavailable):
            await runtime.remove_disk("m-a")
        [disk] = await runtime.list_disks()
        assert disk.complete is (volume == VOLUMES[-1])
        if not disk.complete:
            await assert_not_launched(runtime)
        await runtime.remove_disk("m-a")
        assert await runtime.list_disks() == []
        assert await runtime._list("volumes") == []

    asyncio.run(run())


def test_a_disk_from_a_snapshot_owns_what_it_holds(docker_runtimes):
    write = "cd /data/home; umask 077; echo kept > secret; ln -s /etc/hostname link"
    look = "cd /data/home; id -u; stat -c %u secret link; cat secret"

    async def run():
        runtime = docker_runtimes()
        await runtime.ensure_disk("m-a", 1, None)
        await once(runtime, "m-a", write)
        before = (await once(runtime, "m-a", look)).split()
        await runtime.save_snapshot("m-a", "sn-a")
        await runtime.ensure_disk("m-b", 1, "sn-a")
        uid, secret, link, kept = (await once(runtime, "m-b", look)).split()
        assert uid == secret == link != before[0]
        assert kept == b"kept"
        await runtime.save_snapshot("m-b", "sn-b")
        await runtime.ensure_disk("m-c", 1, "sn-b")
        assert (await once(runtime, "m-c", look)).split()[-1] == b"kept"

    asyncio.run(asyncio.wait_for(run(), 60))


def test_a_foreign_copy_cut_short_is_not_wiped(docker_runtimes):
    seal = snapshot_volumes("sn-shared")[1]

    async def run():
        ours, theirs = docker_runtimes(), docker_runtimes("theirs")
        await theirs.ensure_disk("m-a", 1, None)
        await once(theirs, "m-a", "echo theirs > /data/file")
        theirs.engine = CutShort("POST", seal)
        with pytest.raises(base.RuntimeUnavailable):
            await theirs.save_snapshot("m-a", "sn-shared")

        await ours.ensure_disk("m-b", 1, None)
        with pytest.raises(base.DiskBusy):
            await ours.save_snapshot("m-b", "sn-shared")

        labels = {SNAPSHOT: "sn-shared", SNAPSHOT_BYTES: "1"}
        await theirs._create_volume(seal, Labels=labels)
        await theirs.ensure_disk("m-c", 1, "sn-shared")
        assert await once(theirs, "m-c", "cat /data/file") == b"theirs"

    asyncio.run(asyncio.wait_for(run(), 60))


@pytest.mark.parametrize("removal", ["snapshot", "disk"])
def test_a_stranded_helper_goes_before_the_volumes_it_holds(docker_runtimes, removal):
    files = snapshot_volumes("sn-a")[0]

    async def run():
        runtime = docker_runtimes()
        await runtime.ensure_disk("m-a", 1, None)
        runtime.engine = HelperStays()
        with pytest.raises(base.RuntimeUnavailable):
            await runtime.save_snapshot("m-a", "sn-a")
        runtime.engine = Engine()
        assert len(await helpers(runtime)) == 1

        if removal == "snapshot":
            await runtime.remove_snapshot("sn-a")
            assert await runtime._owner(files) is None
        else:
            await runtime.remove_disk("m-a")
            assert await runtime.list_disks() == []
        assert await helpers(runtime) == []

    asyncio.run(asyncio.wait_for(run(), 60))


def test_a_helper_of_another_install_stays_and_its_volume_stays_busy(docker_runtimes):
    files = snapshot_volumes("sn-a")[0]

    async def run():
        ours, theirs = docker_runtimes(), docker_runtimes("theirs")
        await ours.ensure_disk("m-a", 1, None)
        await ours._create_volume(files, Labels={})
        theirs.engine = HelperStays()
        with pytest.raises(base.RuntimeUnavailable):
            await theirs._copy(disk_volumes("m-a")[0], files, (1, 1))
        theirs.engine = Engine()

        with pytest.raises(base.DiskBusy):
            await ours.remove_snapshot("sn-a")
        assert len(await helpers(theirs)) == 1
        assert await ours._owner(files) == ours.install_id

    asyncio.run(asyncio.wait_for(run(), 60))


def test_a_removal_leaves_a_copy_still_running_alone(docker_runtimes):
    async def run():
        runtime = docker_runtimes()
        await runtime.ensure_disk("m-a", 1, None)
        await once(runtime, "m-a", "echo kept > /data/file")
        engine = RemovesAtStart(lambda: runtime.remove_disk("m-a"))
        runtime.engine = engine
        await runtime.save_snapshot("m-a", "sn-a")
        assert engine.refused == 1
        runtime.engine = Engine()

        await runtime.remove_disk("m-a")
        await runtime.ensure_disk("m-b", 1, "sn-a")
        assert await once(runtime, "m-b", "cat /data/file") == b"kept"

    asyncio.run(asyncio.wait_for(run(), 60))


FILLED = "chmod 711 . && mkdir d && echo hi > d/f && chown 1000 d/f && ln -s f d/l"
FILLED += " && mkfifo p && head -c 32768 /dev/zero > z"  # and the root's mode
CHANGES = "find . -mindepth 1 -delete", "chmod 600 d/f", "chown 0 d/f", "echo ho > d/f"


def test_a_copy_is_compared_by_every_path_and_byte(docker_runtimes):
    async def run():
        runtime = docker_runtimes()
        one, two = (f"hostbox-{runtime.install_id}-{n}" for n in (1, 2))
        for name in (one, two):
            await runtime._create_volume(name, Labels={})
        await runtime._same(two, one)
        await runtime._helper(one, one, (0, 0), f"cd /to && {FILLED}")
        for change in (*CHANGES, "ln -sfn z d/l", "rm p", "mkdir e"):
            await runtime._copy(one, two, (0, 0))
            await runtime._same(one, two)
            await runtime._helper(one, two, (0, 0), f"cd /to && {change}")
            with pytest.raises(base.RuntimeUnavailable, match="differs"):
                await runtime._same(one, two)

    asyncio.run(asyncio.wait_for(run(), 120))
