import asyncio
import functools
import os
import shutil
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from firecracker_rig import FirecrackerRun
from test_firecracker_egress import LISTED, OPENED, through
from test_runtime_contract import (
    assert_one_process_counted_on,
    clock_offset,
    contract,
    counts,
    counts_on_disk,
    guest,
    launch,
    once,
    sh,
    spec,
)

from hostbox.domain import types as t
from hostbox.engine.orphans import kill_orphan
from hostbox.engine.reconciler import RENEW_LEASE
from hostbox.runtime import base
from hostbox.runtime.fake import COUNTER
from hostbox.store.store import Store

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
async def test_the_vmm_and_not_hostboxd_dies_first_when_the_host_is_out_of_memory(
    firecracker_runtimes,
):
    runtime, own = firecracker_runtimes(), Path("/proc/self/oom_score_adj")
    before = own.read_text()
    await launch(runtime)
    assert Path(f"/proc/{vmm_pid(runtime)}/oom_score_adj").read_text() == "500\n"
    assert own.read_text() == before


@contract
async def test_memory_a_guest_frees_goes_back_to_the_host(firecracker_runtimes):
    runtime = firecracker_runtimes()
    await launch(runtime)
    group = runtime._group(runtime._read("i-a"))
    # Process 1 sets it, so freed memory forms the blocks the guest reports.
    proactive = (await sh(runtime, "cat /proc/sys/vm/compaction_proactiveness"))[1]
    assert proactive == b"100\n"
    await sh(runtime, "dd if=/dev/zero of=/dev/null bs=160M count=1")
    peak, deadline = int((group / "memory.peak").read_text()), time.monotonic() + 15
    while int((group / "memory.current").read_text()) > peak - 128 * 2**20:
        assert time.monotonic() < deadline, "the host kept what the guest freed"
        await asyncio.sleep(0.5)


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


async def running(runtime, argv):
    line = 'for f in /proc/[0-9]*/cmdline; do tr "\\0" " " < $f; echo; done'
    return f"{argv} " in (await sh(runtime, line))[1].decode().splitlines()


async def orphan(runtime, store, exec_id, line):
    """A command left running by a hostboxd that is gone, and its open record."""
    row = t.Exec(
        id=exec_id, machine_id="m-a", command=line, exit_code=None,
        timed_out=False, duration_ms=0, started_at=datetime.now(UTC),
    )  # fmt: skip
    with store.records() as tx:
        tx.begin_exec(row)
    command = replace(guest(line), env={base.EXEC_TOKEN: exec_id})
    (await runtime.exec("i-a", command)).ended.cancel()
    return row


async def closes_once_ended(runtime, store, row, argv):
    while not await running(runtime, argv):
        await asyncio.sleep(0.05)
    assert await kill_orphan(store, runtime, row)
    assert not await running(runtime, argv), f"{argv} runs, its record closed"
    with store.transaction() as tx:
        assert [e.exit_code for e in tx.execs("m-a") if e.id == row.id] == [137]


@contract
async def test_an_orphan_keeps_its_record_until_it_has_ended_whatever_its_env(
    firecracker_runtimes, tmp_path
):
    runtime, store = firecracker_runtimes(), Store(tmp_path / "hostbox.db")
    await launch(runtime)
    plain = await orphan(runtime, store, "ex_plain", "sleep 301")
    hidden = await orphan(runtime, store, "ex_hidden", "exec env -i sleep 302")
    restored = await orphan(runtime, store, "ex_restored", "exec env -i sleep 303")
    await closes_once_ended(runtime, store, plain, "sleep 301")
    await closes_once_ended(runtime, store, hidden, "sleep 302")
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await runtime.ensure_instance(replace(spec(runtime), restore=True))
    await closes_once_ended(runtime, store, restored, "sleep 303")
    store.close()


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


def lease(test):
    """A guest booted with the test flag ends after 30 seconds with no renewal."""

    @functools.wraps(test)
    def run_test(firecracker_runtimes):
        runtime = firecracker_runtimes()
        runtime.boot_args += " --test-short-lease"
        return asyncio.run(asyncio.wait_for(test(runtime), 180))

    del run_test.__wrapped__
    return run_test


async def renewed(runtime):
    assert (await (await runtime.exec("i-a", RENEW_LEASE)).wait()).exit_code == 0
    return asyncio.get_running_loop().time()


async def lasted(runtime, since):
    while [i.phase for i in await runtime.list_instances()] == ["ready"]:
        await asyncio.sleep(0.5)
    return asyncio.get_running_loop().time() - since


@lease
async def test_agent_cannot_renew_move_or_remove_the_lease(runtime):
    await launch(runtime)
    lines = ["touch /run/hostbox/lease", "touch -d @0 /run/hostbox/lease",
             "rm -f /run/hostbox/lease", "mv /run/hostbox/lease /run/hostbox/x",
             "chmod 666 /run/hostbox/lease", "rm -rf /run/hostbox",
             "mv /run/hostbox /run/x", "mkdir /run/x"]  # fmt: skip
    for user in ("agent", "desktop"):
        for line in lines:
            said = await sh(runtime, line, user=user, cwd="/")
            assert said[0].exit_code == 1, (line, user, said)
    owned = await sh(runtime, "stat -c '%U %a' /run /run/hostbox /run/hostbox/lease")
    assert owned[1].split() == [b"init", b"755", b"init", b"755", b"init", b"644"]
    renewal = await renewed(runtime)
    assert 25 <= await lasted(runtime, renewal) <= 45


@lease
async def test_a_guest_ends_itself_once_its_lease_goes_unrenewed(runtime):
    await launch(runtime)
    assert (await sh(runtime, "echo kept > /data/file"))[0].exit_code == 0
    await asyncio.sleep(20)
    renewal = await renewed(runtime)
    assert 25 <= await lasted(runtime, renewal) <= 45
    (status,) = await runtime.list_instances()
    assert (status.phase, status.exit_reason) == ("exited", "exited")
    await runtime.destroy_instance("i-a")
    assert await once(runtime, "m-a", "cat /data/file") == b"kept"


@lease
async def test_time_a_guest_spends_suspended_does_not_count(runtime):
    await launch(runtime)
    await renewed(runtime)
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await asyncio.sleep(40)
    await runtime.ensure_instance(replace(spec(runtime), restore=True))
    restored = asyncio.get_running_loop().time()
    await asyncio.sleep(10)
    assert (await sh(runtime, "true"))[0].exit_code == 0
    assert 15 <= await lasted(runtime, restored) <= 45
    await runtime.destroy_instance("i-a")


@lease
async def test_a_guest_suspended_for_over_a_minute_wakes_with_the_hosts_clock(runtime):
    runtime.allowed = lambda: {"m-a": [LISTED]}
    proxied = replace(spec(runtime), network=base.ProxyOnly((LISTED,)))
    await runtime.ensure_disk("m-a", 1, None)
    await runtime.ensure_instance(proxied)
    print(f"offset at boot {await clock_offset(runtime):+.3f} s")
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await asyncio.sleep(65)
    await runtime.ensure_instance(replace(proxied, restore=True))
    offset = await clock_offset(runtime)
    print(f"offset at the first exec after 65 s suspended {offset:+.3f} s")
    assert abs(offset) < 2
    loop = asyncio.get_running_loop()
    started = loop.time()
    assert (await sh(runtime, "sleep 10", timeout_seconds=2))[0].timed_out
    assert loop.time() - started < 5
    assert (await through(runtime, LISTED))[LISTED].startswith(OPENED)
    assert 25 <= await lasted(runtime, await renewed(runtime)) <= 45


async def random_and_clock(runtime, instance):
    """32 bytes of the guest's /dev/urandom, and its clock less the host's."""
    line = "head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \\n'; echo; date +%s.%N"
    before, (status, out, _) = time.time(), await sh(runtime, line, instance)
    after, (drawn, clock) = time.time(), out.decode().split()
    assert status.exit_code == 0
    return drawn, min(float(clock) - before, 0) + max(float(clock) - after, 0)


@contract
async def test_two_restores_of_one_image_differ_in_random_bytes_and_agree_on_the_clock(
    firecracker_runtimes, monkeypatch
):
    """The image is copied, disk and all, as a template snapshot would be used. The
    last two restores skip the reseed, to show what the guest's kernel does alone."""
    runtime = firecracker_runtimes()
    await launch(runtime)
    await runtime.suspend_instance("i-a")
    await runtime.destroy_instance("i-a")
    await asyncio.sleep(3)
    clones = ("m-b", "m-c", "m-d")
    for clone in clones:
        shutil.copytree(runtime.images / "m-a", runtime.images / clone)
        subprocess.run(
            ["cp", "--sparse=always", runtime._disk("m-a"), runtime._disk(clone)],
            check=True,
        )
    seen = {}
    for n, machine in enumerate(("m-a", *clones)):
        if n == 2:
            monkeypatch.setattr(runtime, "_reseed", lambda vm: asyncio.sleep(0))
        instance = f"i-{machine[-1]}"
        restored = replace(spec(runtime, instance, machine), restore=True)
        assert (await runtime.ensure_instance(restored)).phase == "ready"
        seen[machine] = await random_and_clock(runtime, instance)
        await runtime.destroy_instance(instance)
    print(f"restores and what each read: {seen}")
    (a, a_offset), (b, b_offset) = seen["m-a"], seen["m-b"]
    assert a != b and abs(a_offset) < 1 and abs(b_offset) < 1
    print(f"with no reseed the bytes differ: {seen['m-c'][0] != seen['m-d'][0]}")
