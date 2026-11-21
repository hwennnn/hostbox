import asyncio
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_runtime_contract import launch, sh, spec

from hostbox.runtime import base
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import disk_volumes, holder_name, snapshot_volumes

pytestmark = pytest.mark.docker
HOLDERS = {holder_name("disk", "m-a"), holder_name("snapshot", "sn-a")}


def docker(*argv):
    return subprocess.run(("docker", *argv), check=True, capture_output=True).stdout


def listed(kind, install):
    """Only this test's own objects: every listing and prune carries its label."""
    command = ("ps", "-a", "--format", "{{.Names}}") if kind == "ps" else (kind, "ls")
    found = docker(*command, "-q" if kind == "volume" else "--no-trunc",
                   "--filter", f"label=hostbox.install={install}")  # fmt: skip
    return set(found.decode().split())


def prune(kind, install, *flags):
    flags = flags or (("-a",) if kind == "volume" else ())
    said = docker(kind, "prune", "-f", *flags,
                  "--filter", f"label=hostbox.install={install}")  # fmt: skip
    print(f"docker {kind} prune said:", said.decode().replace("\n", " "))


async def saved(runtime):
    """A machine with a file, stopped, and a snapshot of it."""
    await launch(runtime)
    assert (await sh(runtime, "echo kept > /data/home/file"))[0].exit_code == 0
    await runtime.destroy_instance("i-a")
    await runtime.save_snapshot("m-a", "sn-a")
    return {*disk_volumes("m-a"), *snapshot_volumes("sn-a")}


async def reads_kept(runtime, instance, machine):
    await runtime.ensure_instance(spec(runtime, instance, machine))
    assert (await sh(runtime, "cat /data/home/file", instance))[1] == b"kept\n"


def test_another_tools_prunes_take_no_disk_or_snapshot(docker_runtimes):
    async def run():
        runtime = docker_runtimes()
        install = runtime.install_id
        made = await saved(runtime)
        assert listed("ps", install) == HOLDERS
        prune("volume", install)
        assert listed("volume", install) == made
        prune("container", install)
        assert listed("ps", install) == set()
        await runtime.hold_volumes()  # the pass hostboxd runs each reconciler tick
        assert listed("ps", install) == HOLDERS
        prune("volume", install)
        assert listed("volume", install) == made
        await reads_kept(runtime, "i-b", "m-a")
        await runtime.ensure_disk("m-b", 1, "sn-a")
        await reads_kept(runtime, "i-c", "m-b")

    asyncio.run(asyncio.wait_for(run(), 180))


def test_control_without_holders_a_volume_prune_takes_them(docker_runtimes):
    async def run():
        runtime = docker_runtimes()
        runtime._keep = AsyncMock(return_value=False)
        install = runtime.install_id
        made = await saved(runtime)
        assert listed("volume", install) == made
        prune("volume", install)
        files = {*disk_volumes("m-a")[:-1], *snapshot_volumes("sn-a")}
        assert not files & listed("volume", install)
        assert await runtime.list_disks() == [base.DiskInfo("m-a", 2**30, False)]
        assert await runtime.list_snapshots() == []
        with pytest.raises(base.DiskMissing):
            await runtime.ensure_instance(spec(runtime, "i-b"))

    asyncio.run(asyncio.wait_for(run(), 180))


def pooled(runtime):
    """A pool on a folder Docker Desktop shares with its engine, with no XFS quota."""
    root = Path(__file__).parents[2] / "out" / f"pool-{runtime.install_id}"
    runtime.pool = DiskPool(root)
    runtime.pool._limit, runtime.pool.device = AsyncMock(), Mock(return_value=None)
    return root


def every_prune(install):
    """As a person cleans a server by hand: back to back, with no pass between."""
    prune("container", install)
    prune("volume", install)
    prune("system", install, "-a", "--volumes")


def test_on_a_pool_every_prune_back_to_back_takes_no_disk_or_snapshot(docker_runtimes):
    async def run():
        runtime = docker_runtimes()
        root, install = pooled(runtime), runtime.install_id
        try:
            await saved(runtime)
            assert listed("ps", install) == set()
            every_prune(install)
            made = {"hostbox-disk-m-a", *snapshot_volumes("sn-a")}
            assert listed("volume", install) == made
            await reads_kept(runtime, "i-b", "m-a")
            await runtime.ensure_disk("m-b", 1, "sn-a")
            await reads_kept(runtime, "i-c", "m-b")
        finally:
            shutil.rmtree(root, ignore_errors=True)

    asyncio.run(asyncio.wait_for(run(), 180))

