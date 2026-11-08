import asyncio
import os
from pathlib import Path

import pytest

from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import DockerRuntime
from hostbox.store.store import Store

POOL = os.environ.get("HOSTBOX_ISOLATION_POOL")
WRITE = "dd if=/dev/urandom of=/data/kept bs=1M count=3 conv=fsync status=none"
pytestmark = [
    pytest.mark.runs_on("docker"),
    pytest.mark.skipif(not POOL, reason="needs HOSTBOX_ISOLATION_POOL, and root"),
]


def runtime(install_id):
    return DockerRuntime(install_id, pool=DiskPool(Path(POOL)))


def test_a_stopped_pool_disk_counts_and_only_its_install_can_remove_it(lab, unweakened):
    name = lab.machine("attacker")
    assert lab.client.exec(name, {"cmd": WRITE})["exitCode"] == 0
    lab.client.settle(lab.client.act(name, "stop"), 60)
    disk = lab.client.machine(name)["id"]
    ours = Store(unweakened.home / ".hostbox/hostbox.sqlite3").meta.install_id
    assert asyncio.run(runtime(ours).measure_disks())[disk] >= 3 * 2**20
    assert disk not in asyncio.run(runtime("theirs").measure_disks())
    asyncio.run(runtime("theirs").remove_disk(disk))
    assert any(DiskPool(Path(POOL)).folder(disk).rglob("kept"))


def test_a_disk_from_a_pool_snapshot_owns_the_copy_and_leaves_no_stand_in(
    lab, unweakened
):
    client, name = lab.client, lab.machine("attacker")
    write = "cd /data/home && umask 077 && echo kept > secret"
    assert client.exec(name, {"cmd": write})["exitCode"] == 0
    client.settle(client.act(name, "stop"), 60)
    saved = client.save_snapshot(name, "saved")
    client.settle(saved, 120)
    lab.made["copy"] = copy = f"attack-{lab.run_id}-copy"
    client.settle(client.create({"name": copy, "snapshotId": saved["snapshotId"]}), 120)
    assert client.machine(copy)["snapshotId"] == saved["snapshotId"]

    look = "cd /data/home; id -u; stat -c %u secret; cat secret; echo more >> secret"
    said = client.exec(copy, {"cmd": look})
    uid, owner, kept = said["stdout"].split()
    assert (said["exitCode"], uid, kept) == (0, owner, "kept")
    stand_in = f"hostbox-upper-{client.machine(copy)['id']}"
    ours = Store(unweakened.home / ".hostbox/hostbox.sqlite3").meta.install_id
    assert asyncio.run(runtime(ours)._owner(stand_in)) is None
    client.delete_snapshot(saved["snapshotId"], "saved")
