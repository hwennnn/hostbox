import asyncio
import os
import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from firecracker_rig import FirecrackerRun
from test_runtime_contract import (
    assert_one_process_counted_on,
    contract,
    counts,
    counts_on_disk,
    guest,
    launch,
    once,
    sh,
    spec,
)

from hostbox.runtime import base
from hostbox.runtime.fake import COUNTER

pytestmark = pytest.mark.kvm


def vmm_pid(runtime, instance="i-a"):
    group = runtime._group(runtime._read(instance))
    return int((group / "cgroup.procs").read_text().split()[0])


def field(pid, name):
    lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    return next(line.split()[1:] for line in lines if line.startswith(f"{name}:"))


@contract
async def test_a_disk_is_a_sparse_file_of_one_install(firecracker_runtimes):
    ours, theirs = firecracker_runtimes(), firecracker_runtimes("theirs")
    for _ in range(2):
        await ours.ensure_disk("m-a", 1, None)
    assert await ours.list_disks() == [base.DiskInfo("m-a", 2**30)]
    assert 0 < (await ours.measure_disks())["m-a"] < 2**20
    with pytest.raises(base.DiskBusy):
        await theirs.ensure_disk("m-a", 1, None)
    assert [found.name for found in await theirs.list_foreign()] == ["m-a"]
    await theirs.remove_disk("m-a")
    assert await ours.list_disks() == [base.DiskInfo("m-a", 2**30)]
    for _ in range(2):
        await ours.remove_disk("m-a")
    assert await ours.list_disks() == []


@contract
async def test_a_disk_from_a_snapshot_grows_to_the_size_asked(firecracker_runtimes):
    runtime = firecracker_runtimes()
    await runtime.ensure_disk("m-a", 1, None)
    await once(runtime, "m-a", "echo first > /data/file")
    await runtime.save_snapshot("m-a", "sn-a")
    await runtime.ensure_disk("m-b", 2, "sn-a")
    assert base.DiskInfo("m-b", 2 * 2**30) in await runtime.list_disks()
    line = "cat /data/file; df -B1G --output=size /data | tail -1"
    for _ in range(2):
        assert (await once(runtime, "m-b", line)).split() == [b"first", b"2"]


@contract
async def test_a_half_written_snapshot_is_never_listed_and_a_save_replaces_it(
    firecracker_runtimes,
):
    ours, theirs = firecracker_runtimes(), firecracker_runtimes("theirs")
    await ours.ensure_disk("m-a", 1, None)
    await theirs.ensure_disk("m-b", 1, None)
    half = ours._snapshot("sn-a").with_suffix(".tmp")
    half.write_bytes(b"half")
    assert await ours.list_snapshots() == []
    assert await theirs.list_foreign() != []
    assert "snapshot" not in [found.kind for found in await theirs.list_foreign()]
    with pytest.raises(base.DiskBusy):
        await theirs.save_snapshot("m-b", "sn-a")
    size = await ours.save_snapshot("m-a", "sn-a")
    assert await ours.list_snapshots() == [base.SnapshotInfo("sn-a", size)]
    assert not half.exists()

    half.write_bytes(b"half")
    await ours.remove_snapshot("sn-a")
    assert not half.exists()


@contract
async def test_a_save_holds_the_disk_lock_and_leaves_anothers_alone(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    await runtime.ensure_disk("m-a", 1, None)
    runtime._lock("m-a")
    with pytest.raises(base.DiskBusy):
        await runtime.save_snapshot("m-a", "sn-a")
    assert "m-a" in runtime.locks
    assert await runtime.list_snapshots() == []
    runtime._unlock("m-a")
    await runtime.save_snapshot("m-a", "sn-a")
    assert "m-a" not in runtime.locks


@contract
async def test_each_vmm_runs_jailed_under_its_own_uid_netns_and_cgroup(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    await launch(runtime)
    await launch(runtime, "i-b", "m-b")
    first, second = vmm_pid(runtime), vmm_pid(runtime, "i-b")

    uid = runtime._read("i-a").uid
    assert field(first, "Uid") == [str(uid)] * 4
    assert field(first, "Gid") == [str(uid)] * 4
    assert field(first, "Uid") != field(second, "Uid")
    assert (field(first, "Seccomp"), field(first, "NoNewPrivs")) == (["2"], ["1"])
    networks = {os.readlink(f"/proc/{pid}/ns/net") for pid in (first, second, "self")}
    assert len(networks) == 3
    cgroup = Path(f"/proc/{first}/cgroup").read_text()
    assert cgroup == f"0::/hostbox.slice/{uid}\n"
    assert {"rootfs", "data", "vmlinux"} <= set(os.listdir(f"/proc/{first}/root"))
    assert "etc" not in os.listdir(f"/proc/{first}/root")


@contract
async def test_destroy_leaves_no_process_network_cgroup_or_jail(firecracker_runtimes):
    runtime = firecracker_runtimes()
    await launch(runtime)
    vm, pid = runtime._read("i-a"), vmm_pid(runtime)
    jail, group = runtime._jail(vm), runtime._group(vm)
    assert runtime._disk("m-a").stat()[3:5] == (2, vm.uid)

    await runtime.destroy_instance("i-a")

    assert not Path(f"/proc/{pid}").exists()
    assert not Path(f"/var/run/netns/hostbox-{vm.uid}").exists()
    assert not group.exists() and not jail.parent.exists()
    assert runtime._disk("m-a").stat()[3:6] == (1, 0, 0)
    assert "m-a" not in runtime.locks


@contract
async def test_a_restarted_hostboxd_keeps_the_guest_and_the_disk_lock(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    first = await launch(runtime)
    os.close(runtime.locks.pop("m-a"))

    reborn = firecracker_runtimes()
    assert "m-a" in reborn.locks
    assert await reborn.ensure_instance(spec(reborn)) == first
    assert (await sh(reborn, "true"))[0].exit_code == 0
    with pytest.raises(base.DiskBusy):
        await reborn.ensure_instance(spec(reborn, "i-b"))
    await reborn.destroy_instance("i-a")
    assert await reborn.list_instances() == []


@contract
async def test_a_dead_vmm_is_listed_as_exited_and_holds_its_disk_until_destroyed(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    await launch(runtime)
    os.kill(vmm_pid(runtime), 9)
    while runtime._alive(runtime._read("i-a")):
        await asyncio.sleep(0.001)

    (status,) = await runtime.list_instances()
    assert (status.phase, status.exit_reason) == ("exited", "exited")
    assert (await runtime.ensure_instance(spec(runtime))).phase == "exited"
    with pytest.raises(base.RuntimeUnavailable):
        await sh(runtime, "true")
    with pytest.raises(base.DiskBusy):
        await runtime.ensure_instance(spec(runtime, "i-b"))
    await runtime.destroy_instance("i-a")
    await launch(runtime, "i-b")


@contract
async def test_a_restored_guest_suspends_again(firecracker_runtimes):
    runtime = firecracker_runtimes()
    await launch(runtime)
    await runtime.exec("i-a", guest(COUNTER))
    seen = len(await counts(runtime, 3))
    for _ in range(2):
        await runtime.suspend_instance("i-a")
        await runtime.destroy_instance("i-a")
        await runtime.ensure_instance(replace(spec(runtime), restore=True))
        lines = await counts(runtime, seen + 2)
        assert_one_process_counted_on(lines)
        seen = len(lines)


async def connected(runtime, target):
    for _ in range(200):
        try:
            return await runtime.open_stream("i-a", target)
        except base.RuntimeUnavailable:
            await asyncio.sleep(0.01)
    raise AssertionError(f"{target} never listened")


@contract
async def test_open_stream_reaches_a_port_and_a_socket_as_its_user(
    firecracker_runtimes,
):
    runtime = firecracker_runtimes()
    await launch(runtime)
    port = "socat TCP-LISTEN:7000,bind=127.0.0.1,fork EXEC:cat"
    await runtime.exec("i-a", guest(port))
    reader, writer = await connected(runtime, base.TcpPort(7000))
    writer.write(b"over tcp\n")
    assert await reader.readline() == b"over tcp\n"
    writer.close()

    socket = "socat UNIX-LISTEN:/tmp/echo,mode=600,fork EXEC:cat"
    await runtime.exec("i-a", guest(socket))
    reader, writer = await connected(runtime, base.UnixSocket("/tmp/echo", "agent"))
    writer.write(b"over a socket\n")
    assert await reader.readline() == b"over a socket\n"
    writer.close()

    with pytest.raises(base.RuntimeUnavailable):
        await runtime.open_stream("i-a", base.UnixSocket("/tmp/echo", "desktop"))
    with pytest.raises(base.RuntimeUnavailable):
        await runtime.open_stream("i-a", base.TcpPort(7001))


@contract
async def test_stats_and_stdin_and_the_machines_env(firecracker_runtimes):
    runtime = firecracker_runtimes()
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(replace(spec(runtime), env={"FROM_MACHINE": "yes"}))

    stats = await runtime.stats("i-a")
    assert 0 < stats.mem_bytes < stats.mem_limit_bytes <= 256 * 2**20
    assert stats.pids > 0 and stats.disk_used_bytes is not None

    data = os.urandom(100_000)
    handle = await runtime.exec("i-a", replace(guest("cat"), stdin=data))
    output = b"".join([chunk async for _, chunk in handle.output()])
    assert output == data and (await handle.wait()).exit_code == 0

    assert (await sh(runtime, "printenv FROM_MACHINE"))[1] == b"yes\n"
    assert (await sh(runtime, "printenv FROM_MACHINE", user="init"))[0].exit_code == 1
    environ = (await sh(runtime, "cat /proc/1/environ", user="init"))[1]
    assert b"FROM_MACHINE" not in environ


@contract
async def test_two_data_directories_boot_apart_and_clean_up_apart(
    firecracker_runtimes, firecracker_template, tmp_path
):
    root, digest = firecracker_template
    shutil.copytree(root / "templates", tmp_path / "templates", copy_function=os.link)
    run = FirecrackerRun(tmp_path, digest)
    ours, theirs = firecracker_runtimes(), run()
    await launch(ours)
    await launch(theirs)
    uids = {field(vmm_pid(runtime), "Uid")[0] for runtime in (ours, theirs)}
    assert len(uids) == 2

    held = ours._read("i-a")
    stale = theirs._save(replace(held, instance_id="i-b", machine_id="m-b"))
    theirs._jail(stale).parent.mkdir()
    await theirs.destroy_instance("i-b")
    await theirs.destroy_instance("i-a")
    assert (await sh(ours, "true"))[0].exit_code == 0

    await ours.destroy_instance("i-a")
    run.clean()


@pytest.mark.parametrize("written", [False, True])
@contract
async def test_a_cut_suspend_keeps_the_command_and_finishes_on_retry(
    firecracker_runtimes, monkeypatch, written
):
    runtime = firecracker_runtimes()
    await launch(runtime)
    await runtime.exec("i-a", guest(COUNTER))
    await counts(runtime, 3)
    real = runtime._api

    async def cut(vm, method, path, body):
        if path != "/snapshot/create" or written:
            await real(vm, method, path, body)
        if path == "/snapshot/create":
            raise base.RuntimeUnavailable("hostboxd died here")

    with monkeypatch.context() as patched:
        patched.setattr(runtime, "_api", cut)
        with pytest.raises(base.RuntimeUnavailable):
            await runtime.suspend_instance("i-a")
    os.close(runtime.locks.pop("m-a"))

    reborn = firecracker_runtimes()
    assert [i.phase for i in await reborn.list_instances()] == ["starting"]
    await reborn.suspend_instance("i-a")
    assert [i.phase for i in await reborn.list_instances()] == ["exited"]
    await reborn.destroy_instance("i-a")
    suspended = await counts_on_disk(reborn)
    await reborn.ensure_instance(replace(spec(reborn), restore=True))
    assert_one_process_counted_on(await counts(reborn, len(suspended) + 2))
    await reborn.destroy_instance("i-a")
