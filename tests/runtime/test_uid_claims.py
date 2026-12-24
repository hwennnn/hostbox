import asyncio
import errno
import os
from itertools import islice
from unittest.mock import patch

import pytest

from hostbox.runtime import base, uid_claims
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.uid_claims import configured


class SharedEngine:
    def __init__(self, readers=1):
        self.volumes = {}
        self.readers = asyncio.Barrier(readers)
        self.cut_after_landing = False

    async def request(self, method, path, body=None, **_):
        name = path.split("/")[-1]
        if path.startswith("/volumes?"):
            found = [v for v in self.volumes.values() if "hostbox.uid" in v["Labels"]]
            await self.readers.wait()
            return 200, {"Volumes": found}
        if path == "/volumes/create":
            self.volumes[body["Name"]] = body
            if self.cut_after_landing and "hostbox.uid" in body["Labels"]:
                raise base.RuntimeUnavailable("the reply was lost")
            return 201, {"Mountpoint": f"/v/{body['Name']}/_data"}
        if path.startswith(("/containers/json", "/images/json")):
            return 200, []
        if method == "DELETE":
            del self.volumes[name]
            return 204, None
        return (200, self.volumes[name]) if name in self.volumes else (404, None)

    def uid(self, machine_id):
        return self.volumes[f"hostbox-disk-{machine_id}"]["Labels"]["hostbox.uid"]


class Pool(DiskPool):
    def __init__(self, root, refuse=False):
        super().__init__(root)
        self.projects, self.refuse = [], refuse

    async def _limit(self, machine_id, project, size_gib):
        if self.refuse:
            raise base.RuntimeUnavailable("xfs_quota said no")
        self.projects.append(project)


@pytest.fixture
def claims(tmp_path, monkeypatch):
    folder = tmp_path / "run" / "uids"
    folder.parent.mkdir()
    monkeypatch.setattr(uid_claims, "CLAIMS", folder)
    return folder


def held(claims):
    return sorted(link.name for link in claims.iterdir())


def test_two_runtimes_on_one_engine_never_share_a_range(tmp_path, claims):
    pool = Pool(tmp_path / "pool")

    async def scenario():
        engine = SharedEngine(readers=2)
        first = DockerRuntime("install-a", engine, pool=pool)
        second = DockerRuntime("install-b", engine, pool=pool)
        await asyncio.gather(
            first.ensure_disk("m-a", 1, None), second.ensure_disk("m-b", 1, None)
        )
        return engine

    engine = asyncio.run(scenario())
    assert {engine.uid("m-a"), engine.uid("m-b")} == {"201000", "202000"}
    assert sorted(pool.projects) == [1, 2]
    assert os.readlink(claims / engine.uid("m-a")) == "install-a"
    assert os.readlink(claims / engine.uid("m-b")) == "install-b"


@pytest.mark.usefixtures("no_volume_holders")
def test_a_range_claimed_elsewhere_on_the_host_is_passed_over(claims):
    claims.mkdir()
    os.symlink("another-install", claims / "201000")
    engine = SharedEngine()
    asyncio.run(DockerRuntime("ours", engine).ensure_disk("m-a", 1, None))
    assert engine.uid("m-a") == "202000"


@pytest.mark.usefixtures("no_volume_holders")
def test_a_removed_disk_frees_its_range(claims):
    engine = SharedEngine()
    runtime = DockerRuntime("ours", engine)

    async def scenario():
        await runtime.ensure_disk("m-a", 1, None)
        assert held(claims) == ["201000"]
        await runtime.remove_disk("m-a")
        assert held(claims) == []
        await runtime.ensure_disk("m-b", 1, None)

    asyncio.run(scenario())
    assert engine.uid("m-b") == "201000"


def test_a_refused_quota_frees_its_claim(tmp_path, claims):
    runtime = DockerRuntime("ours", SharedEngine(), pool=Pool(tmp_path, refuse=True))
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.ensure_disk("m-a", 1, None))
    assert held(claims) == []


def test_a_create_that_may_have_landed_keeps_its_claim(claims):
    engine = SharedEngine()
    engine.cut_after_landing = True
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(DockerRuntime("ours", engine).ensure_disk("m-a", 1, None))
    assert held(claims) == ["201000"]


def test_a_host_with_no_run_folder_has_only_the_lock(tmp_path, monkeypatch):
    folder = tmp_path / "absent" / "uids"
    monkeypatch.setattr(uid_claims, "CLAIMS", folder)
    assert uid_claims.claim(201000, "ours") and uid_claims.claim(201000, "theirs")
    uid_claims.release(201000)
    assert not folder.parent.exists()


def test_a_microvm_uid_is_never_in_a_docker_range():
    block = configured({})
    microvms = set(islice(block.microvm_uids(), 100_000))
    ranges = [block.first, *islice(block.disk_ranges(), 50)]
    docker = {first + user for first in ranges for user in range(uid_claims.RANGE_SIZE)}
    assert max(microvms) > max(docker) and not microvms & docker


def test_a_claim_that_cannot_be_written_refuses_the_disk(claims):
    denied = OSError(errno.EACCES, "denied")
    runtime = DockerRuntime("ours", SharedEngine())
    with patch("os.symlink", side_effect=denied):
        with pytest.raises(base.RuntimeUnavailable):
            asyncio.run(runtime.ensure_disk("m-a", 1, None))


def test_a_failed_removal_keeps_the_disk_its_range_and_its_project(tmp_path, claims):
    pool, engine = Pool(tmp_path), SharedEngine()
    runtime = DockerRuntime("ours", engine, pool=pool)
    asyncio.run(runtime.ensure_disk("m-old", 1, None))
    kept = pool.folder("m-old") / "kept"
    kept.write_text("disk contents")

    with patch("os.scandir", side_effect=OSError(errno.EIO, "injected")):
        with pytest.raises(base.RuntimeUnavailable):
            asyncio.run(runtime.remove_disk("m-old"))

    assert kept.exists()
    assert "hostbox-disk-m-old" in engine.volumes
    assert held(claims) == ["201000"]

    asyncio.run(runtime.ensure_disk("m-new", 1, None))
    assert engine.uid("m-new") == "202000"
    assert pool.projects == [1, 2]


def test_a_failed_removal_succeeds_on_the_next_try(tmp_path, claims):
    pool, engine = Pool(tmp_path), SharedEngine()
    runtime = DockerRuntime("ours", engine, pool=pool)
    asyncio.run(runtime.ensure_disk("m-old", 1, None))

    with patch("os.scandir", side_effect=OSError(errno.EIO, "injected")):
        with pytest.raises(base.RuntimeUnavailable):
            asyncio.run(runtime.remove_disk("m-old"))
    asyncio.run(runtime.remove_disk("m-old"))

    assert not pool.folder("m-old").exists()
    assert engine.volumes == {}
    assert held(claims) == []


def test_a_disk_whose_folder_is_already_gone_still_loses_its_volume(tmp_path):
    pool, engine = Pool(tmp_path), SharedEngine()
    runtime = DockerRuntime("ours", engine, pool=pool)
    asyncio.run(runtime.ensure_disk("m-a", 1, None))
    pool.folder("m-a").rmdir()
    asyncio.run(runtime.remove_disk("m-a"))
    assert engine.volumes == {}


def test_a_file_lost_inside_a_folder_that_stays_is_a_failed_removal(tmp_path):
    pool = Pool(tmp_path)
    pool.folder("m-a").mkdir(parents=True)
    with patch("shutil.rmtree", side_effect=FileNotFoundError("inner")):
        with pytest.raises(base.RuntimeUnavailable):
            asyncio.run(pool.remove("m-a"))


def test_a_volume_with_no_labels_is_not_ours_to_empty(tmp_path):
    pool, engine = Pool(tmp_path), SharedEngine()
    pool.folder("m-a").mkdir(parents=True)
    engine.volumes["hostbox-disk-m-a"] = {"Labels": None}
    asyncio.run(DockerRuntime("ours", engine, pool=pool).remove_disk("m-a"))
    assert pool.folder("m-a").is_dir()


def test_unwritable_claims_never_advise_removing_shared_state(claims):
    with patch("os.symlink", side_effect=PermissionError("denied")):
        with pytest.raises(base.HostRefused) as refused:
            uid_claims.claim(201000, "ours")
    assert "remove " not in str(refused.value)
    assert "shared" in str(refused.value)
