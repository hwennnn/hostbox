import asyncio
import json
import logging
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from hostbox.runtime import base
from hostbox.runtime.docker import HOLD, INSTALL, TEMPLATE, DockerRuntime
from hostbox.runtime.docker import disk_volumes as disk
from hostbox.runtime.docker import snapshot_volumes as snapshot

BASE = f"sha256:{'b' * 64}"
TAGS = ["hostbox-template-base:latest"]
IMAGE = {"Id": BASE, "Labels": {TEMPLATE: "base"}, "RepoTags": TAGS}
DISK, SNAPSHOT = "hostbox-keep-disk-m1", "hostbox-keep-snapshot-s1"


class Engine:
    """As the engine keeps them: a container's mount makes a volume that is missing,
    and a volume a container mounts cannot be removed."""

    def __init__(self):
        self.volumes, self.containers, self.warnings = {}, {}, []

    def mounted(self):
        return {m["Source"] for c in self.containers.values() for m in c["Mounts"]}

    def prune_volumes(self):  # docker volume prune -a
        self.volumes = {k: v for k, v in self.volumes.items() if k in self.mounted()}

    def holder(self, name, install="ours"):
        labels = {INSTALL: install, HOLD: "disk"}
        self.containers[name] = {"Id": name, "Names": [f"/{name}"], "Labels": labels}
        self.containers[name]["Mounts"] = []

    async def request(self, method, path, body=None, **_):
        url, query = urlsplit(path), parse_qs(urlsplit(path).query)
        name = (url.path.split("/") + [""] * 3)[2]
        filters = json.loads(query.get("filters", ["{}"])[0])
        pairs = [label.partition("=") for label in filters.get("label", [])]
        found = {"/images/json": [IMAGE], "/containers/json": self.containers.values()}
        if url.path in (*found, "/volumes"):
            listed = [
                x for x in found.get(url.path, self.volumes.values())
                if all(x["Labels"].get(k) == v if s else k in x["Labels"]
                       for k, s, v in pairs)
                and all(n == f"^{x['Names'][0]}$" for n in filters.get("name", []))
            ]  # fmt: skip
            if url.path != "/volumes":
                return 200, listed
            warned = {"Warnings": self.warnings} if self.warnings else {}
            return 200, {"Volumes": [] if warned else listed} | warned
        if url.path == "/volumes/create":
            made = body | {"Mountpoint": f"/v/{body['Name']}"}
            return 201, self.volumes.setdefault(body["Name"], made)
        if url.path == "/containers/create":
            if body["Image"] != BASE:
                return 404, {"message": "no such image"}
            mounts = body["HostConfig"].get("Mounts", [])
            for mount in mounts:
                self.volumes.setdefault(mount["Source"], {"Labels": {}})
            self.holder(query["name"][0])
            self.containers[query["name"][0]] |= {"Mounts": mounts, "Body": body}
            return 201, {}
        if method == "DELETE" and url.path.startswith("/volumes/"):
            if name in self.mounted():
                return 409, {"message": "volume is in use"}
            return 204, self.volumes.pop(name)
        if method == "DELETE":
            return 204, self.containers.pop(name)
        return (200, self.volumes[name]) if name in self.volumes else (404, None)


def made_and_snapshotted(engine):
    docker = DockerRuntime("ours", Mock(request=engine.request))
    docker._copy = AsyncMock(return_value=5)
    asyncio.run(docker.ensure_disk("m1", 1, None))
    asyncio.run(docker.save_snapshot("m1", "s1"))
    return docker


def test_a_disk_and_a_snapshot_are_held_from_the_start_and_outlive_a_volume_prune():
    engine = Engine()
    made_and_snapshotted(engine)
    held = {*disk("m1"), *snapshot("s1")}
    assert set(engine.containers) == {DISK, SNAPSHOT} and engine.mounted() == held
    body = engine.containers[DISK]["Body"]
    assert body["Labels"] == {INSTALL: "ours", HOLD: "disk"}
    assert body["HostConfig"]["NetworkMode"] == "none"
    assert body["HostConfig"]["CapDrop"] == ["ALL"]
    assert all(m["ReadOnly"] for m in body["HostConfig"]["Mounts"])
    engine.prune_volumes()
    assert set(engine.volumes) == held


def test_a_holder_goes_with_its_disk_or_snapshot():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    asyncio.run(docker.remove_snapshot("s1"))
    asyncio.run(docker.remove_disk("m1"))
    assert engine.containers == {} and engine.volumes == {}


def test_a_pruned_holder_comes_back_on_the_next_pass_and_is_said_once(caplog):
    engine = Engine()
    docker = made_and_snapshotted(engine)
    engine.containers.clear()  # docker container prune
    with caplog.at_level(logging.WARNING):
        asyncio.run(docker.hold_volumes())
        asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == {DISK, SNAPSHOT}
    assert len(caplog.messages) == 1 and "2 disks" in caplog.messages[0]


def test_volumes_from_before_holders_are_adopted_and_a_stale_holder_goes():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    engine.containers.clear()
    engine.holder("hostbox-keep-disk-gone")
    engine.holder("hostbox-keep-disk-theirs", install="theirs")
    docker.newest = "sha256:untagged since"
    asyncio.run(docker.hold_volumes())
    docker.holding = lambda template_id: True
    asyncio.run(docker.hold_templates())
    assert set(engine.containers) >= {DISK, SNAPSHOT, "hostbox-keep-disk-theirs"}
    assert "hostbox-keep-disk-gone" not in engine.containers


def test_a_volume_already_gone_is_not_made_again_by_a_holder():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    engine.containers.clear()
    del engine.volumes[disk("m1")[0]]
    asyncio.run(docker.hold_volumes())
    assert disk("m1")[0] not in engine.volumes


def test_a_holder_set_aside_by_a_move_cut_short_goes_only_once_one_is_made_again():
    engine = Engine()
    docker, aside = made_and_snapshotted(engine), f"{DISK}-moving"
    engine.containers[aside] = {**engine.containers.pop(DISK), "Id": aside,
                                "Names": [f"/{aside}"]}  # fmt: skip
    docker.newest, docker.list_templates = "sha256:gone", AsyncMock(return_value=[])
    asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == {aside, SNAPSHOT}
    docker.newest = BASE
    asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == {DISK, SNAPSHOT}


def test_a_listing_of_volumes_with_warnings_removes_no_holder():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    engine.warnings.append("a volume driver did not answer")
    with pytest.raises(base.RuntimeUnavailable, match="in part"):
        asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == {DISK, SNAPSHOT}
    engine.warnings.clear()
    asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == {DISK, SNAPSHOT}
