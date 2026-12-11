import asyncio
import errno
import json
import os
import shutil
from dataclasses import replace

import pytest

from hostbox.runtime import base, uid_claims
from hostbox.runtime import firecracker as fc
from hostbox.runtime import microvm_net as net
from hostbox.runtime.firecracker import FirecrackerRuntime
from hostbox.runtime.uid_claims import UidBlock

RESTORE = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 2, 256, base.NoNetwork(), {}, True
)
OTHER_UID = 4242


@pytest.fixture
def given(tmp_path, monkeypatch):
    """A runtime whose host calls are recorded: every owner change and every argv."""
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "uids")
    runtime = _built(tmp_path, "ours", "m-a")
    runtime.chowned, runtime.argvs, real_fstat = [], [], os.fstat

    def no_chown_by_path(*_):
        raise AssertionError("an owner changed through a path")

    def fchown(descriptor, uid, gid):
        runtime.chowned.append((real_fstat(descriptor).st_ino, uid))

    def fstat(descriptor):
        found = real_fstat(descriptor)
        uid = dict(runtime.chowned).get(found.st_ino, found.st_uid)
        fields = (*found[:4], uid, uid, *found[6:10])
        return os.stat_result(fields, {"st_blksize": found.st_blksize})

    async def api(*_):
        pass

    monkeypatch.setattr(os, "chown", no_chown_by_path)
    monkeypatch.setattr(os, "fchown", fchown)
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(fc, "_run", lambda *argv: runtime.argvs.append(argv))
    monkeypatch.setattr(runtime, "_api", api)
    return runtime


def _built(root, install, machine):
    runtime = FirecrackerRuntime(install, root, "/usr/bin/true", "/usr/bin/true")
    (root / "templates").mkdir(exist_ok=True)
    (root / "templates" / "base-b.ext4").write_bytes(b"root")
    (root / "templates" / "vmlinux-1").write_bytes(b"kernel")
    runtime._disk(machine).write_bytes(b"disk")
    os.truncate(runtime._disk(machine), 2**30)
    image = runtime.images / machine
    image.mkdir()
    for name in ("state", "mem", "run"):
        (image / name).write_text(name)
    return runtime


def _restore(runtime):
    return asyncio.run(runtime.ensure_instance(RESTORE))


def test_a_restore_changes_owners_only_through_descriptors(given):
    files = given._disk("m-a"), *(given.images / "m-a" / n for n in ("state", "mem"))
    inodes = {path.stat().st_ino for path in files}
    _restore(given)
    uid = int(given.argvs[-1][2])
    assert {inode for inode, to in given.chowned if to == uid} == inodes


def test_the_vmm_is_first_to_die_when_the_host_runs_out_of_memory(
    given, tmp_path, monkeypatch
):
    monkeypatch.setattr(fc, "SLICE", tmp_path / "slice")
    monkeypatch.setattr(fc, "PROC", tmp_path / "proc")

    def jailer(*argv):
        group = tmp_path / "slice" / str(argv[argv.index("--id") + 1])
        group.mkdir(parents=True)
        (group / "cgroup.procs").write_text("77\n78\n")
        (tmp_path / "proc" / "77").mkdir(parents=True)
        (tmp_path / "proc" / "77" / "oom_score_adj").write_text("0\n")

    monkeypatch.setattr(fc, "_run", lambda *argv: "--id" in argv and jailer(*argv))
    monkeypatch.setattr(given, "_alive", lambda _: False)
    _restore(given)
    assert (tmp_path / "proc" / "77" / "oom_score_adj").read_text() == "500"


def test_a_vmm_forked_after_the_first_read_is_adjusted_too(
    given, tmp_path, monkeypatch
):
    monkeypatch.setattr(fc, "SLICE", tmp_path / "slice")
    monkeypatch.setattr(fc, "PROC", tmp_path / "proc")
    group = tmp_path / "slice" / "9"
    group.mkdir(parents=True)
    (group / "cgroup.procs").write_text("77\n")

    def forks(_):  # The listed jailer exits and its child, at 0, takes its place.
        (tmp_path / "proc" / "78").mkdir(parents=True, exist_ok=True)
        (tmp_path / "proc" / "78" / "oom_score_adj").write_text("0\n")
        (group / "cgroup.procs").write_text("78\n")
        monkeypatch.setattr(fc.time, "sleep", lambda _: None)

    monkeypatch.setattr(fc.time, "sleep", forks)
    monkeypatch.setattr(given, "_group", lambda _: group)
    given._first_to_die(None)
    assert (tmp_path / "proc" / "78" / "oom_score_adj").read_text() == "500"


def test_a_launch_names_each_step_it_took(given):
    with base.timed("launch") as steps:
        _restore(given)
    assert list(steps.taken) == ["claim", "jail", "jailer", "load"]
    assert steps.failed is None and all(s >= 0 for s in steps.taken.values())


def test_a_launch_that_fails_names_the_step_it_failed_in(given, monkeypatch):
    def refused(*argv):
        if argv[0] == given.jailer:
            raise base.RuntimeUnavailable("the jailer refused")

    monkeypatch.setattr(fc, "_run", refused)
    with pytest.raises(base.RuntimeUnavailable), base.timed("launch") as steps:
        _restore(given)
    assert (list(steps.taken), steps.failed) == (["claim", "jail", "jailer"], "jailer")


def test_a_symlink_where_an_image_file_should_be_is_refused(given, tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("host")
    (given.images / "m-a" / "state").unlink()
    (given.images / "m-a" / "state").symlink_to(outside)
    with pytest.raises(base.ImageMissing):
        _restore(given)
    assert outside.stat().st_ino not in {inode for inode, _ in given.chowned}
    assert not [argv for argv in given.argvs if argv[0] == "/usr/bin/true"]
    assert list((given.jails / "firecracker").iterdir()) == []


def test_a_hard_link_where_an_image_file_should_be_is_refused(given, tmp_path):
    template = tmp_path / "templates" / "base-b.ext4"
    (given.images / "m-a" / "mem").unlink()
    os.link(template, given.images / "m-a" / "mem")
    with pytest.raises(base.ImageMissing):
        _restore(given)
    assert template.stat().st_ino not in {inode for inode, _ in given.chowned}


def test_the_jailer_gets_its_own_pid_namespace_and_a_file_size_limit(given):
    _restore(given)
    argv = [str(word) for word in given.argvs[-1]]
    assert "--new-pid-ns" in argv
    at = argv.index(f"fsize={2**30}")
    assert argv[at - 1] == "--resource-limit"


def test_suspend_refuses_a_symlink_the_vmm_left_in_its_jail(given, tmp_path):
    vm = fc._Vm("i-b", "m-b", os.getuid(), "run-2", {}, "", "suspended", 256)
    jail = given._jail(vm)
    jail.mkdir(parents=True)
    (jail / "mem").write_text("mem")
    (jail / "state").symlink_to(tmp_path / "outside")
    with pytest.raises(base.RuntimeUnavailable):
        given._keep_image(vm)
    assert not (given.images / "m-b").exists()


def test_suspend_refuses_a_hard_link_the_vmm_left_in_its_jail(given):
    vm = fc._Vm("i-b", "m-b", OTHER_UID, "run-2", {}, "", "suspended", 256)
    jail = given._jail(vm)
    jail.mkdir(parents=True)
    os.link(given._disk("m-a"), jail / "data")
    os.link(jail / "data", jail / "state")
    (jail / "mem").write_text("mem")
    with pytest.raises(base.RuntimeUnavailable):
        given._keep_image(vm)
    assert not (given.images / "m-b").exists()
    (jail / "state").write_text("state")
    (jail / "mem").write_text("mem")
    given._keep_image(vm)
    assert (given.images / "m-b" / "run").read_text() == "run-2"


def test_a_dangling_file_does_not_stop_list_images(given, tmp_path):
    (given.images / "m-b").mkdir()
    (given.images / "m-b" / "run").write_text("run-2")
    (given.images / "m-b" / "state").symlink_to(tmp_path / "gone")
    listed = asyncio.run(given.list_images())
    assert sorted(image.machine_id for image in listed) == ["m-a", "m-b"]


@pytest.mark.parametrize("gone", ["disks", "images"])
def test_a_uid_that_still_owns_a_file_is_skipped(given, monkeypatch, tmp_path, gone):
    mine = os.getuid()
    monkeypatch.setattr(UidBlock, "microvm_uids", lambda _: iter([mine, OTHER_UID]))
    for path in given._disk("m-a"), *(given.images / "m-a").iterdir():
        path.unlink()
    shutil.rmtree(_built(tmp_path, "theirs", "m-z").installs / "theirs" / gone)
    assert given._claim_uid("m-q") == OTHER_UID


def _theirs(given, root, machine):
    theirs = _built(root, "theirs", machine)
    theirs._api = given._api
    spec = replace(RESTORE, instance_id="i-z", machine_id=machine)
    asyncio.run(theirs.ensure_instance(spec))
    uid = int(given.argvs[-1][2])
    asyncio.run(theirs.destroy_instance("i-z"))
    kept = [theirs._disk(machine), *(theirs.images / machine).iterdir()]
    return uid, {dict(given.chowned).get(path.stat().st_ino, 0) for path in kept}


def test_files_go_back_to_root_before_another_root_takes_the_uid(given, tmp_path):
    uid, owners = _theirs(given, tmp_path / "elsewhere", "m-a")
    assert given._claim_uid("m-q") == uid and owners == {0}


def test_a_uid_freed_after_a_scan_owns_no_file_when_it_is_taken(given, monkeypatch):
    scan, ended = given._held_uids, {}

    def stale():
        held = scan()
        ended["uid"], ended["owners"] = _theirs(given, given.root, "m-z")
        return held

    monkeypatch.setattr(given, "_held_uids", stale)
    assert given._claim_uid("m-q") == ended["uid"] and ended["owners"] == {0}


def test_a_file_that_cannot_go_back_to_root_keeps_the_uid_claimed(given, monkeypatch):
    _restore(given)
    uid, recorded = int(given.argvs[-1][2]), os.fchown

    def refused(*_):
        raise PermissionError(errno.EPERM, "refused")

    monkeypatch.setattr(os, "fchown", refused)
    with pytest.raises(base.RuntimeUnavailable):
        asyncio.run(given.destroy_instance("i-a"))
    assert os.readlink(uid_claims.CLAIMS / str(uid)) == given.owner
    assert given._claim_uid("m-q") != uid
    monkeypatch.setattr(os, "fchown", recorded)
    asyncio.run(given.destroy_instance("i-a"))
    assert not (uid_claims.CLAIMS / str(uid)).exists()


def test_a_record_claims_its_uid_again_after_a_reboot_empties_run(given, tmp_path):
    _restore(given)
    uid = given.argvs[-1][2]
    (uid_claims.CLAIMS / uid).unlink()
    again = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    assert os.readlink(uid_claims.CLAIMS / uid) == again.owner


def test_a_proxied_boot_gives_the_guest_its_network_in_vm_json(given, monkeypatch):
    monkeypatch.setattr(given, "_join", lambda vm: None)
    proxied = replace(RESTORE, network=base.ProxyOnly(("example.com",)), restore=False)
    asyncio.run(given.ensure_instance(proxied))
    vm = given._read("i-a")
    config = json.loads((given._jail(vm) / "vm.json").read_text())
    assert config["boot-source"]["boot_args"].endswith(f" {net.boot_arg(vm.net)}")


def test_a_swept_leftover_gives_its_files_back_before_its_uid_goes(given, tmp_path):
    _restore(given)
    uid = int(given.argvs[-1][2])
    given._record("i-a").unlink()
    for descriptor in given.locks.values():
        os.close(descriptor)
    again = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    asyncio.run(again.destroy_instance(f"hostbox-{uid}"))
    kept = [again._disk("m-a"), *(again.images / "m-a").iterdir()]
    assert {dict(given.chowned).get(path.stat().st_ino, 0) for path in kept} == {0}
    assert not (uid_claims.CLAIMS / str(uid)).exists()


@pytest.mark.parametrize("unread", ["ours/disks", "ours/snapshots", "theirs/disks"])
def test_a_folder_that_cannot_be_read_decides_nothing(given, monkeypatch, unread):
    """A folder read is whole or fails: one that fails is no empty listing, so no
    disk or snapshot is listed gone and no uid is handed out from it."""
    _built(given.installs.parent, "theirs", "m-z")
    folder, iterdir = given.installs / unread, fc.Path.iterdir

    def refused(path):
        if path == folder:
            raise PermissionError(errno.EACCES, "refused", str(path))
        return iterdir(path)

    monkeypatch.setattr(fc.Path, "iterdir", refused)
    uid_claims.CLAIMS.mkdir(exist_ok=True)
    claims = set(uid_claims.CLAIMS.iterdir())
    calls = {"ours/disks": [given.list_disks, given.measure_disks],
             "ours/snapshots": [given.list_snapshots]}.get(unread, [])  # fmt: skip
    for call in calls:
        with pytest.raises(base.RuntimeUnavailable, match="refused"):
            asyncio.run(call())
    if unread.endswith("disks"):
        with pytest.raises(base.RuntimeUnavailable, match="refused"):
            _restore(given)
        assert set(uid_claims.CLAIMS.iterdir()) == claims
        assert not list((given.jails / "firecracker").iterdir())


def test_the_jailer_copies_firecracker_from_the_jails_own_filesystem(given):
    """The jailer copies its exec file into each jail with copy_file_range, which a
    filesystem with reflinks clones only from a file on itself."""
    _restore(given)
    argv = [str(word) for word in given.argvs[-1]]
    kept = fc.Path(argv[argv.index("--exec-file") + 1])
    assert kept.name == "firecracker"
    assert kept.is_relative_to(given.root) and not kept.is_symlink()
    assert kept.stat().st_dev == given.jails.stat().st_dev
    assert kept.read_bytes() == fc.Path("/usr/bin/true").read_bytes()
    assert kept.stat().st_mode & 0o7777 == 0o755


@pytest.mark.parametrize("found", ["older", "torn", "writable", "symlink"])
def test_a_start_puts_back_the_release_firecracker_beside_the_jails(tmp_path, found):
    release = tmp_path / "release-firecracker"
    release.write_bytes(b"\x7fELF new")
    release.chmod(0o755)
    kept = tmp_path / "data" / "installs" / "ours" / "firecracker"
    kept.parent.mkdir(parents=True)
    if found == "symlink":
        kept.symlink_to(release)
    else:
        old = {"older": b"\x7fELF old", "torn": b"\x7fEL"}
        kept.write_bytes(old.get(found, b"\x7fELF new"))
        kept.chmod(0o775 if found == "writable" else 0o755)
    data = tmp_path / "data"
    runtime = FirecrackerRuntime("ours", data, "/usr/bin/true", str(release))
    assert runtime.firecracker == str(kept)
    assert not kept.is_symlink() and kept.read_bytes() == b"\x7fELF new"
    assert kept.stat().st_mode & 0o7777 == 0o755
    assert [p.name for p in kept.parent.iterdir() if p.name.startswith(".")] == []


def test_a_pool_with_no_room_for_the_copy_starts_on_the_release_firecracker(
    tmp_path, monkeypatch, caplog
):
    """The copy saves writes. A start must not wait on it, nor run a stale one."""
    release = tmp_path / "release-firecracker"
    release.write_bytes(b"\x7fELF new")
    release.chmod(0o755)
    kept = tmp_path / "data" / "installs" / "ours" / "firecracker"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"\x7fELF old")
    kept.chmod(0o755)

    def full(fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(fc.os, "fsync", full)
    data = tmp_path / "data"
    runtime = FirecrackerRuntime("ours", data, "/usr/bin/true", str(release))
    assert runtime.firecracker == str(release)
    assert not kept.exists() and not (kept.parent / ".firecracker.new").exists()
    assert "No space left" in caplog.text
