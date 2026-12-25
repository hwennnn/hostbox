import errno
import fcntl
import os
import shutil
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from test_runtime_contract import contract

from hostbox.domain import types as t
from hostbox.engine.orphans import kill_orphan
from hostbox.runtime import base, uid_claims
from hostbox.runtime import firecracker as fc
from hostbox.store.store import Store

SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
)


def full(*_):
    raise OSError(errno.ENOSPC, "No space left on device")


class Stubbed(fc.FirecrackerRuntime):
    def _launch(self, vm, spec):
        self._jail(vm).mkdir()
        self._group(vm).mkdir()
        (self._group(vm) / "cgroup.procs").write_text("")

    def guest_is(self, pid):
        vm = self._save(replace(self._read("i-a"), phase="ready"))
        (self._group(vm) / "cgroup.procs").write_text(str(pid))
        (self._group(vm) / "memory.max").write_text("320000000")
        return vm


@pytest.fixture
def make(tmp_path, monkeypatch):
    monkeypatch.setattr(fc, "SLICE", tmp_path / "slice")
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "claims")
    monkeypatch.setattr(fc, "FLUSH_SECONDS", 0.05)
    fc.SLICE.mkdir()

    def runtime(data="data"):
        made = Stubbed("ours", tmp_path / data, jailer="true", firecracker="true")
        made._disk("m-a").touch()
        return made

    return runtime


@pytest.fixture
def child():
    process = subprocess.Popen(["sleep", "30"])
    yield process
    process.kill()
    process.wait()


@pytest.fixture
def store(tmp_path):
    made = Store(tmp_path / "hostbox.db")
    yield made
    made.close()


def open_exec(store):
    row = t.Exec(
        id="ex_1", machine_id="m-a", command="sleep 30", exit_code=None,
        timed_out=False, duration_ms=0, started_at=datetime.now(UTC),
    )  # fmt: skip
    with store.records() as tx:
        tx.begin_exec(row)
    return row


def is_open(store):
    with store.transaction() as tx:
        return bool(tx.open_execs())


async def phases(runtime):
    return [i.phase for i in await runtime.list_instances()]


@contract
async def test_a_uid_is_host_wide_and_a_stale_record_of_one_touches_nothing(
    make, child
):
    ours, theirs = make("one"), make("two")
    await ours.ensure_instance(SPEC)
    await theirs.ensure_instance(SPEC)
    assert ours._read("i-a").uid != theirs._read("i-a").uid
    held = ours.guest_is(child.pid)
    stale = theirs._save(replace(held, instance_id="i-b", machine_id="m-b"))
    theirs._jail(stale).parent.mkdir()

    assert await phases(theirs) == ["exited", "exited"]
    with pytest.raises(base.RuntimeUnavailable):
        await theirs.suspend_instance("i-b")
    await theirs.destroy_instance("i-b")

    assert child.poll() is None
    assert (ours._group(held) / "memory.max").read_text() == "320000000"
    assert await phases(ours) == ["ready"]


@pytest.mark.parametrize("failing", ["_launch", "_save", "_claim_uid"])
@contract
async def test_a_full_disk_at_launch_is_unavailable_and_holds_nothing(
    make, monkeypatch, failing
):
    runtime = make()
    with monkeypatch.context() as patched:
        patched.setattr(runtime, failing, full)
        patched.setattr(runtime, "_make_disk", full)
        with pytest.raises(base.RuntimeUnavailable):
            await runtime.ensure_instance(SPEC)
        with pytest.raises(base.RuntimeUnavailable):
            await runtime.ensure_disk("m-new", 1, None)

    assert await runtime.list_instances() == []
    assert not list((runtime.jails / "firecracker").iterdir())
    with runtime._disk("m-a").open("rb") as file:
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    await runtime.ensure_instance(SPEC)
    assert runtime._read("i-a").uid == next(runtime.uids.microvm_uids())


@contract
async def test_a_microvm_skips_every_uid_of_a_docker_range(make):
    runtime = make()
    uid_claims.CLAIMS.mkdir()
    for uid in range(200_000, 201_001):
        os.symlink("another-install", uid_claims.CLAIMS / str(uid))
    await runtime.ensure_instance(SPEC)
    assert runtime._read("i-a").uid == 201_003
    assert [p.name for p in (runtime.jails / "firecracker").iterdir()] == ["201003"]


@pytest.mark.parametrize("cut", ["/vm", "/snapshot/create"])
@contract
async def test_an_interrupted_suspend_is_not_an_exited_guest(
    make, monkeypatch, store, child, cut
):
    runtime = make()
    await runtime.ensure_instance(SPEC)
    vm = runtime.guest_is(child.pid)
    row = open_exec(store)
    cuts = [cut]

    async def snapshot(_, __, method, path, body):
        if path in cuts:
            raise base.RuntimeUnavailable("hostboxd died here")
        if path == "/snapshot/create":
            for name in ("state", "mem"):
                (runtime._jail(vm) / name).write_text(name)

    monkeypatch.setattr(fc.FirecrackerRuntime, "_api", snapshot)
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.suspend_instance("i-a")

    reborn = make()
    assert await phases(reborn) == ["starting"]
    assert not await kill_orphan(store, reborn, row)
    assert is_open(store)

    cuts.clear()
    await reborn.suspend_instance("i-a")
    assert await phases(reborn) == ["exited"]


@contract
async def test_an_image_published_between_the_two_reads_keeps_the_command(store):
    images = []

    class Publishing:
        async def list_images(self):
            return list(images)

        async def list_instances(self):
            images.append(base.ImageInfo("m-a", "run-1", 1))
            return []

    assert not await kill_orphan(store, Publishing(), open_exec(store))
    assert is_open(store)


def vanishing(monkeypatch, doomed, remove):
    left, real = [remove], Path.stat

    def raced(path, *args, **kwargs):
        if left and path.is_relative_to(doomed):
            left.pop()()
        return real(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", raced)


@contract
async def test_an_image_removed_during_the_listing_is_absent(make, monkeypatch):
    runtime = make()
    for machine in ("m-a", "m-b"):
        (runtime.images / machine).mkdir()
        (runtime.images / machine / "run").touch()
    vanishing(monkeypatch, runtime.images / "m-a", lambda: runtime._drop_image("m-a"))
    assert [found.machine_id for found in await runtime.list_images()] == ["m-b"]


@pytest.mark.parametrize(
    ("listing", "folder", "name"),
    [
        ("list_disks", "disks", "m-b.ext4"),
        ("measure_disks", "disks", "m-b.ext4"),
        ("list_templates", "templates", "old-bb.ext4"),
    ],
)
@contract
async def test_a_removed_file_is_absent(make, monkeypatch, listing, folder, name):
    runtime = make()
    path = getattr(runtime, folder)
    path.mkdir(exist_ok=True)
    (path / name).touch()
    vanishing(monkeypatch, path / name, (path / name).unlink)
    assert name.split(".")[0] not in str(await getattr(runtime, listing)())


@contract
async def test_a_foreign_folder_that_is_not_there_is_absent(make):
    runtime = make()
    (runtime.installs / "theirs").mkdir()
    assert await runtime.list_foreign() == []


@pytest.mark.parametrize(
    ("listing", "unreadable"),
    [
        ("list_templates", "templates"),
        ("list_disks", "installs/ours/disks"),
        ("measure_disks", "installs/ours/disks"),
        ("list_instances", "installs/ours/instances"),
        ("list_images", "installs/ours/images"),
        ("list_foreign", "installs/theirs/images"),
    ],
)
@contract
async def test_a_failed_read_is_not_an_empty_list(make, tmp_path, listing, unreadable):
    runtime = make()
    path = tmp_path / "data" / unreadable
    shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("")
    with pytest.raises(base.RuntimeUnavailable):
        await getattr(runtime, listing)()
