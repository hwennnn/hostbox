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


class Engine:
    """As the engine keeps them: a container's mount makes a volume that is missing,
    and a volume a container mounts cannot be removed."""

    def __init__(self):
        self.volumes, self.containers, self.warnings = {}, {}, []
        self.unheld = []  # volumes a removed container left with nothing running on
        self.calls, self.prune_at, self.start = 0, 0, (204, None)

    def mounted(self, running=False):
        return {m["Name"] for c in self.containers.values() for m in c["Mounts"]
                if not running or c["State"] == "running"}  # fmt: skip

    def prune_containers(self):  # docker container prune
        kept = {k: c for k, c in self.containers.items() if c["State"] == "running"}
        self.containers = kept

    def prune_volumes(self):  # docker volume prune -a: never one with options
        kept = self.mounted() | {k for k, v in self.volumes.items() if v.get("Options")}
        self.volumes = {k: v for k, v in self.volumes.items() if k in kept}

    def holder(self, name, install="ours", kind="disk", state="created", mounts=()):
        labels = {INSTALL: install, HOLD: kind}
        mounts = [{"Name": m, "Destination": f"/{m}"} for m in mounts]
        self.containers[name] = {"Id": name, "Names": [f"/{name}"], "Labels": labels,
                                 "State": state, "ImageID": BASE, "Mounts": mounts}

    async def request(self, method, path, body=None, **_):
        self.calls += 1
        if self.calls == self.prune_at:  # another tool's, between two of hostbox's
            self.prune_containers()
            self.prune_volumes()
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
            made["Options"] = body.get("DriverOpts")
            return 201, self.volumes.setdefault(body["Name"], made)
        if url.path == "/containers/create":
            if body["Image"] != BASE:
                return 404, {"message": "no such image"}
            mounts = body["HostConfig"].get("Mounts", [])
            for mount in mounts:
                self.volumes.setdefault(mount["Source"], {"Labels": {}})
            self.holder(query["name"][0], mounts=[m["Source"] for m in mounts])
            made = {"Labels": body["Labels"], "Body": body}
            self.containers[query["name"][0]] |= made
            return 201, {}
        if url.path.startswith("/containers/") and name not in self.containers:
            return 404, {"message": f"No such container: {name}"}
        if url.path.endswith("/start"):
            if self.start[0] == 204:
                self.containers[name]["State"] = "running"
            return self.start
        if method == "DELETE" and url.path.startswith("/volumes/"):
            if name in self.mounted():
                return 409, {"message": "volume is in use"}
            return 204, self.volumes.pop(name)
        if method == "DELETE":
            gone = self.containers.pop(name)
            left = {m["Name"] for m in gone["Mounts"]} - self.mounted(running=True)
            self.unheld += sorted(left & self.volumes.keys())
            return 204, None
        return (200, self.volumes[name]) if name in self.volumes else (404, None)


def made_and_snapshotted(engine, snapshot_id="s1"):
    """A copy's helper mounts its target, which the engine makes if it is gone."""
    docker = DockerRuntime("ours", Mock(request=engine.request))
    docker._copy = AsyncMock(side_effect=lambda _, to, __: engine.volumes.setdefault(
        to, {"Labels": {}}) and 5)  # fmt: skip
    asyncio.run(docker.ensure_disk("m1", 1, None))
    asyncio.run(docker.save_snapshot("m1", snapshot_id))
    return docker


def test_with_no_pool_one_running_holder_keeps_every_disk_and_snapshot_from_prunes():
    engine = Engine()
    made_and_snapshotted(engine)
    held = {*disk("m1"), *snapshot("s1")}
    [holder] = engine.containers.values()  # not on the overlay, which has options
    assert holder["State"] == "running" and engine.mounted() == held - {disk("m1")[-1]}
    assert holder["Names"][0].startswith("/hostbox-keep-ours-")
    body = engine.containers[holder["Id"]]["Body"]
    assert body["Labels"] == {INSTALL: "ours", HOLD: "volumes"}
    assert body["User"] == "65534:65534" and body["Entrypoint"][0] == "sleep"
    walls = {"NetworkMode": "none", "CapDrop": ["ALL"], "ReadonlyRootfs": True,
             "PidsLimit": 8, "Memory": 2**24, "MemorySwap": 2**24,
             "RestartPolicy": {"Name": "unless-stopped"}}  # fmt: skip
    assert walls.items() <= body["HostConfig"].items()
    assert all(m["ReadOnly"] and m["VolumeOptions"]["NoCopy"]
               for m in body["HostConfig"]["Mounts"])  # fmt: skip
    engine.prune_containers()
    engine.prune_volumes()
    assert set(engine.volumes) == held


def test_each_change_runs_the_new_holder_before_the_old_one_goes():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    for machine in ("m2", "m3"):
        asyncio.run(docker.ensure_disk(machine, 1, None))
    asyncio.run(docker.save_snapshot("m2", "s2"))
    assert engine.unheld == [] and len(engine.containers) == 1
    asyncio.run(docker.remove_snapshot("s1"))
    asyncio.run(docker.remove_disk("m1"))
    assert set(engine.unheld) == {*disk("m1")[:-1], *snapshot("s1")}  # then removed
    assert engine.mounted() == {*disk("m2")[:-1], *disk("m3")[:-1], *snapshot("s2")}


def test_a_holder_goes_with_its_disk_or_snapshot():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    asyncio.run(docker.remove_snapshot("s1"))
    asyncio.run(docker.remove_disk("m1"))
    assert engine.containers == {} and engine.volumes == {}


def test_a_pruned_holder_comes_back_on_the_next_pass_and_is_said_once(caplog):
    engine = Engine()
    docker = made_and_snapshotted(engine)
    engine.containers.clear()  # docker rm -f, or a stop and a container prune
    with caplog.at_level(logging.WARNING):
        asyncio.run(docker.hold_volumes())
        asyncio.run(docker.hold_volumes())
    assert [c["State"] for c in engine.containers.values()] == ["running"]
    assert len(caplog.messages) == 1 and "5 volumes" in caplog.messages[0]
    [old] = engine.containers.values()
    old["State"] = "exited"  # an uninstall's docker stop, then a reinstall
    asyncio.run(docker.hold_volumes())
    assert [c["State"] for c in engine.containers.values()] == ["running"]
    assert old["Id"] not in engine.containers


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
    mine = [n for n in engine.containers if n.startswith("hostbox-keep-ours-")]
    assert len(mine) == 1 and "hostbox-keep-disk-theirs" in engine.containers
    assert "hostbox-keep-disk-gone" not in engine.containers


def test_a_volume_already_gone_is_not_made_again_by_a_holder():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    engine.containers.clear()
    del engine.volumes[disk("m1")[0]]
    asyncio.run(docker.hold_volumes())
    assert disk("m1")[0] not in engine.volumes


MAKES = {"save": (lambda d: d.save_snapshot("m1", "s1"), snapshot("s1")),
         "create": (lambda d: d.ensure_disk("m2", 1, None), disk("m2")),
         "restore": (lambda d: d.ensure_disk("m2", 1, "s0"), disk("m2"))}  # fmt: skip


@pytest.mark.parametrize("change", MAKES)
def test_what_a_change_made_is_held_before_it_is_said_or_the_change_fails(change):
    """The engine makes a volume a mount names, so a prune between a volume's making
    and its holder could leave an empty one that looks real."""
    outcomes = []
    for at in range(99):  # 0: the new holder's start fails; else a prune at a call
        engine = Engine()
        docker = made_and_snapshotted(engine, "s0")
        old, (make, made) = dict(engine.containers), MAKES[change]
        engine.prune_at = engine.calls + at if at else 0
        engine.start = engine.start if at else (500, {"message": "it broke"})
        try:
            outcomes.append(asyncio.run(make(docker)) or True)
        except base.RuntimeUnavailable as why:
            outcomes.append(False)
            assert at or "it broke" in str(why) and engine.containers == old
        held = set(made) if outcomes[-1] else set()
        assert set(made) & engine.volumes.keys() == held, at
        assert all(v["Labels"] for v in engine.volumes.values()), at
        engine.prune_containers()
        engine.prune_volumes()
        assert {*disk("m1"), *snapshot("s0")} | held <= engine.volumes.keys(), at
        if engine.calls < engine.prune_at:
            break
    assert outcomes[0] is False and False in outcomes[1:] and outcomes[-1]


def test_a_listing_of_volumes_with_warnings_removes_no_holder():
    engine = Engine()
    docker = made_and_snapshotted(engine)
    held = set(engine.containers)
    engine.warnings.append("a volume driver did not answer")
    with pytest.raises(base.RuntimeUnavailable, match="in part"):
        asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == held
    engine.warnings.clear()
    asyncio.run(docker.hold_volumes())
    assert set(engine.containers) == held


def test_a_save_asked_again_keeps_the_snapshot_when_its_holder_cannot_start():
    """Only what this call made goes when the hold fails: a sealed snapshot stays."""
    engine = Engine()
    docker = made_and_snapshotted(engine)
    before = set(engine.volumes)
    engine.containers.clear()
    engine.start = (500, {"message": "it broke"})
    with pytest.raises(base.RuntimeUnavailable, match="it broke"):
        asyncio.run(docker.save_snapshot("m1", "s1"))
    assert set(engine.volumes) == before


def test_a_disk_found_whole_is_held_before_it_is_said_to_exist():
    """A run killed between a disk's making and its holder: the next asks again, and
    is not told the disk exists while no holder runs over it."""
    engine = Engine()
    docker = made_and_snapshotted(engine)

    async def killed(names, remove):
        raise asyncio.CancelledError

    docker._hold_made = killed
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(docker.ensure_disk("m2", 1, None))
    after = DockerRuntime("ours", Mock(request=engine.request))
    engine.start = (500, {"message": "it broke"})
    with pytest.raises(base.RuntimeUnavailable, match="it broke"):
        asyncio.run(after.ensure_disk("m2", 1, None))
    assert set(disk("m2")) <= set(engine.volumes)
    engine.start = (204, None)
    asyncio.run(after.ensure_disk("m2", 1, None))
    engine.prune_containers()
    engine.prune_volumes()
    assert set(disk("m2")) <= set(engine.volumes)
