import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from test_docker_volume_holders import IMAGE, Engine, made_and_snapshotted

from hostbox.runtime import base
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import HOLD, INSTALL, SNAPSHOT, DockerRuntime
from hostbox.runtime.docker import disk_volumes as disk
from hostbox.runtime.docker import snapshot_volumes as snapshot


class Pruned(Engine):
    """moby's VolumesService.Prune takes only volumes whose Options() are empty."""

    async def request(self, method, path, body=None, **kw):
        if path == "/volumes/create":
            body = body | {"Options": body.get("DriverOpts") or None}
        return await super().request(method, path, body, **kw)

    def prune_volumes(self):  # docker volume prune -a
        self.volumes = {
            k: v for k, v in self.volumes.items()
            if k in self.mounted() or v.get("Options")
        }  # fmt: skip


def on_a_pool(engine, root):
    pool = DiskPool(root)
    pool._limit = AsyncMock()
    docker = DockerRuntime("ours", Mock(request=engine.request), pool=pool)
    docker._copy = AsyncMock(return_value=5)
    asyncio.run(docker.ensure_disk("m1", 1, None))
    asyncio.run(docker.save_snapshot("m1", "s1"))
    return docker


def test_on_a_pool_no_prune_takes_a_disk_or_a_snapshot_and_hostbox_removes_them(
    tmp_path,
):
    engine = Pruned()
    docker = on_a_pool(engine, tmp_path)
    assert engine.containers == {}  # nothing to hold, so no holder to prune
    folder = tmp_path / "snapshots" / "s1"
    for name in snapshot("s1"):
        assert engine.volumes[name]["Options"]["device"] == str(folder)
    engine.prune_volumes()
    assert set(engine.volumes) == {*disk("m1", ()), *snapshot("s1")}
    asyncio.run(docker.remove_snapshot("s1"))
    assert not folder.exists() and set(engine.volumes) == {*disk("m1", ())}


def test_a_pool_holds_only_what_a_prune_could_take(tmp_path):
    engine = Pruned()
    docker = on_a_pool(engine, tmp_path)
    seal = {SNAPSHOT: "s0", "hostbox.snapshot_bytes": "5"}
    for name, labels in zip(snapshot("s0"), ({}, seal), strict=True):  # from before
        labels |= {"hostbox.install": "ours"}
        engine.volumes[name] = {"Name": name, "Labels": labels, "Options": None}
    engine.holder("hostbox-keep-snapshot-s1")
    asyncio.run(docker.hold_volumes())
    [holder] = engine.containers.values()
    assert holder["State"] == "running" and engine.mounted() == set(snapshot("s0"))


def test_a_disk_or_snapshot_gone_says_what_took_it_and_what_to_do(tmp_path):
    engine = Pruned()
    docker = on_a_pool(engine, tmp_path)
    for name in snapshot("s1"):
        del engine.volumes[name]
    with pytest.raises(base.DiskMissing) as gone:
        asyncio.run(docker.ensure_disk("m2", 1, "s1"))
    assert "prune of unused Docker volumes; delete the snapshot" in gone.value.reason
    del engine.volumes[disk("m1", ())[0]]
    with pytest.raises(base.DiskMissing) as gone:
        asyncio.run(docker.ensure_instance(Mock(machine_id="m1")))
    assert "prune of unused Docker volumes; delete the machine" in gone.value.reason


def test_a_holder_another_tool_removed_is_counted_as_put_back_once():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    asyncio.run(docker.hold_volumes())
    engine.containers.clear()  # docker container prune
    asyncio.run(docker.hold_volumes())
    asyncio.run(docker.hold_volumes())
    assert docker.put_back == 1


def test_a_version_whose_holder_stands_gets_its_tag_back_after_an_image_prune():
    image, version = IMAGE["Id"], IMAGE["Id"][7:19]
    tags = {f"hostbox-template-base:{version}"}
    held = {"Names": [f"/hostbox-hold-ours-base-{version}"], "ImageID": image,
            "Labels": {INSTALL: "ours", HOLD: "base"}, "State": "running"}  # fmt: skip

    async def request(method, path, body=None, **_):
        if path.startswith("/images/json"):
            return 200, [IMAGE | {"RepoTags": sorted(tags)}]
        if path == f"/images/{image}/json":
            return 200, {"RepoTags": sorted(tags), "Config": IMAGE}
        if path.startswith("/containers/json"):
            return 200, [held | {"Id": "h", "Command": "sleep 2147483647"}]
        if path.startswith(f"/images/{image}/tag?"):
            tags.add("hostbox-template-base:" + path.rpartition("tag=")[2])
        return 201, {}

    docker = DockerRuntime("ours", Mock(request=request), holding=lambda id: True)
    asyncio.run(docker.hold_templates())
    tags.clear()  # docker system prune -a, on the containerd image store
    asyncio.run(docker.hold_templates())
    assert tags == {f"hostbox-template-base:{version}"}
