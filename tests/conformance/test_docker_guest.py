import asyncio
import subprocess
from uuid import uuid4

import pytest
from docker_rig import DockerRun

from hostbox.engine.reconciler import RENEW_LEASE
from hostbox.runtime import base
from hostbox.runtime.fake import COUNTER

pytestmark = pytest.mark.docker


async def guest(runtime, line, stdin=None):
    argv = ["bash", "-lc", line]
    spec = base.ExecSpec(argv, "/data", {}, stdin, "agent", 10)
    handle = await runtime.exec("i-a", spec)
    output = b"".join([chunk async for _, chunk in handle.output()])
    return await handle.wait(), output


async def started(make, env=None):
    runtime = make()
    await runtime.ensure_disk("m-a", 1, None)
    network = base.NoNetwork()
    await runtime.ensure_instance(
        base.InstanceSpec(
            "i-a",
            "m-a",
            runtime.install_id,
            "r",
            runtime.digest,
            1,
            256,
            network,
            env or {},
            False,
        )
    )
    return runtime


HOOK = """[ "$(id -un)" = agent ] && return
id -u >>/tmp/hook-ran
mkdir -p /run/hostbox
touch /run/hostbox/lease
chmod 666 /run/hostbox/lease
"""
LOOK = "cat /tmp/hook-ran; id -u init; stat -c %a /run/hostbox/lease"


async def rebooted(runtime, env):
    await runtime.destroy_instance("i-a")
    await runtime.ensure_instance(
        base.InstanceSpec(
            "i-a", "m-a", runtime.install_id, "r", runtime.digest, 1, 256,
            base.NoNetwork(), env, False,
        )
    )  # fmt: skip


async def as_init(runtime, spec):
    handle = await runtime.exec("i-a", spec)
    return await handle.wait()


def test_a_guests_hook_never_runs_as_init(docker_runtimes):
    async def scenario():
        env = {"BASH_ENV": "/data/hook"}
        runtime = await started(docker_runtimes, env)
        await guest(runtime, f"cat >/data/hook <<'END'\n{HOOK}END")
        assert (await as_init(runtime, RENEW_LEASE)).exit_code == 0
        hang = base.ExecSpec(["/usr/bin/sleep", "30"], "/", {}, None, "init", 1)
        assert (await as_init(runtime, hang)).timed_out
        for _ in range(2):
            _, output = await guest(runtime, LOOK)
            assert output.split()[-1] == b"644", output
            assert b"No such file" in output, output
            await rebooted(runtime, env)

    asyncio.run(scenario())


def test_a_guests_hook_runs_as_init_with_the_env_in_the_container(docker_runtimes):
    async def scenario():
        env = {"BASH_ENV": "/data/hook"}
        runtime = await started(docker_runtimes, env)
        await guest(runtime, f"cat >/data/hook <<'END'\n{HOOK}END")
        real = runtime.engine.request

        async def with_the_env(method, path, body=None, **options):
            if path.startswith("/containers/create"):
                body = body | {"Env": ["BASH_ENV=/data/hook"]}
            return await real(method, path, body, **options)

        runtime.engine.request = with_the_env
        await rebooted(runtime, env)
        _, output = await guest(runtime, LOOK)
        ran, init, mode = output.split()
        assert (ran, mode) == (init, b"666"), output

    asyncio.run(scenario())


def test_data_is_mounted_nosuid_nodev(docker_runtimes):
    async def scenario():
        runtime = await started(docker_runtimes)
        line = "grep ' /data ' /proc/self/mountinfo"
        _, mountinfo = await guest(runtime, line)
        assert {b"rw", b"nosuid", b"nodev"} <= set(mountinfo.split()[5].split(b","))

    asyncio.run(scenario())


def test_two_machines_run_as_different_host_uids_with_the_same_names(docker_runtimes):
    async def scenario():
        runtime = await started(docker_runtimes)
        await runtime.ensure_disk("m-b", 1, None)
        await runtime.ensure_instance(
            base.InstanceSpec(
                "i-b", "m-b", runtime.install_id, "r", runtime.digest, 1, 256,
                base.NoNetwork(), {}, False,
            )
        )  # fmt: skip
        line = "id -u; id -un; echo $HOME; cd; touch here /data/there; ls -d $PWD"
        spec = base.ExecSpec(["bash", "-lc", line], "/data", {}, None, "agent", 10)
        first, second = [
            b"".join([c async for _, c in (await runtime.exec(i, spec)).output()])
            for i in ("i-a", "i-b")
        ]
        one, two = first.split(), second.split()
        assert one[1:] == two[1:] == [b"agent", b"/data/home", b"/data/home"]
        assert int(one[0]) >= 200000 and int(two[0]) >= 200000
        assert one[0] != two[0]

    asyncio.run(scenario())


def test_each_user_owns_its_home_after_a_restart(docker_runtimes):
    async def scenario():
        runtime = await started(docker_runtimes)
        spec = base.InstanceSpec(
            "i-2", "m-a", runtime.install_id, "r", runtime.digest, 1, 256,
            base.NoNetwork(), {}, False,
        )  # fmt: skip
        await guest(runtime, "echo kept > /data/home/file")
        await runtime.destroy_instance("i-a")
        await runtime.ensure_instance(spec)
        line = "cat /data/home/file; stat -c %U /data/home /data/desktop"
        exec_spec = base.ExecSpec(["bash", "-lc", line], "/", {}, None, "desktop", 10)
        handle = await runtime.exec("i-2", exec_spec)
        output = b"".join([chunk async for _, chunk in handle.output()])
        assert output.split() == [b"kept", b"agent", b"desktop"]

    asyncio.run(scenario())


def test_the_first_exec_after_a_start_knows_its_user(docker_runtimes):
    async def scenario():
        runtime = docker_runtimes()
        await runtime.ensure_disk("m-a", 1, None)
        for run in range(20):
            spec = base.InstanceSpec(
                f"i-{run}", "m-a", runtime.install_id, "r", runtime.digest, 1, 256,
                base.NoNetwork(), {}, False,
            )  # fmt: skip
            await runtime.ensure_instance(spec)
            argv = ["bash", "-c", "id -un; echo $HOME"]
            exec_spec = base.ExecSpec(argv, "/", {}, None, "agent", 10)
            handle = await runtime.exec(f"i-{run}", exec_spec)
            output = b"".join([chunk async for _, chunk in handle.output()])
            assert output.split() == [b"agent", b"/data/home"]
            await runtime.destroy_instance(f"i-{run}")

    asyncio.run(scenario())


def test_removing_a_disk_leaves_no_volume(docker_runtimes):
    async def scenario():
        runtime = docker_runtimes()
        await runtime.ensure_disk("m-a", 1, None)
        await runtime.remove_disk("m-a")
        label = f"label=hostbox.install={runtime.install_id}"
        argv = ["docker", "volume", "ls", "-q", "--filter", label]
        assert subprocess.run(argv, capture_output=True, check=True).stdout == b""

    asyncio.run(scenario())


def test_cleanup_leaves_another_runs_objects(docker_runtimes):
    bystander = f"hostbox-bystander-{uuid4().hex}"
    label = f"hostbox.install={bystander}"
    argv = ["docker", "volume", "create", "--label", label, bystander]
    subprocess.run(argv, check=True, capture_output=True)
    try:
        run = DockerRun()
        run()
        run.clean()
        inspect = ["docker", "volume", "inspect", bystander]
        assert subprocess.run(inspect, capture_output=True).returncode == 0
    finally:
        subprocess.run(["docker", "volume", "rm", bystander], capture_output=True)


def test_stdin_reaches_the_guest_and_ends(docker_runtimes):
    async def scenario():
        status, output = await guest(await started(docker_runtimes), "cat", b"hello\n")
        assert (status.exit_code, output) == (0, b"hello\n")

    asyncio.run(scenario())


def test_a_flood_nobody_reads_is_cut_and_drained(docker_runtimes):
    async def scenario():
        runtime = await started(docker_runtimes)
        flood = "head -c 4M /dev/zero; head -c 4M /dev/zero >&2; echo done > /tmp/done"
        spec = base.ExecSpec(["bash", "-lc", flood], "/data", {}, None, "agent", 10)
        handle = await runtime.exec("i-a", spec)
        status = await handle.wait()
        assert (status.exit_code, status.truncated) == (0, True)
        held = [chunk async for chunk in handle.output()]
        assert sum(len(data) for _, data in held) == 2 * 2**20
        assert (await guest(runtime, "cat /tmp/done"))[1] == b"done\n"

    asyncio.run(scenario())


def test_a_reader_behind_a_killed_command_gets_all_it_wrote(docker_runtimes):
    async def scenario():
        runtime = await started(docker_runtimes)
        count = "for i in $(seq 256); do head -c 65536 /dev/zero; echo $i >/tmp/n; done"
        argv = ["bash", "-c", f"{count}; sleep 30"]
        spec = base.ExecSpec(argv, "/", {}, None, "agent", 1)
        handle = await runtime.exec("i-a", spec)
        output = handle.output()
        got = len((await anext(output))[1])
        await asyncio.sleep(4)
        got += sum([len(data) async for _, data in output])
        status = await handle.wait()
        written = int((await guest(runtime, "cat /tmp/n"))[1]) * 2**16
        assert (status.exit_code, status.timed_out) == (124, True)
        assert (got >= written, status.truncated) == (True, False)

    asyncio.run(scenario())


def test_a_kill_sent_as_an_exec_starts_ends_it(docker_runtimes):
    """The engine answers the start before the command has its token, which a kill
    finds it by: about 1 kill in 20 sent at once came before it on Engine 29.1."""
    counted = "cat /data/count 2>/dev/null | wc -l"

    async def scenario():
        runtime = await started(docker_runtimes)
        spec = base.ExecSpec(["bash", "-c", COUNTER], "/data", {}, None, "agent", 60)
        for _ in range(40):
            handle = await runtime.exec("i-a", spec)
            await handle.kill()
            assert (await asyncio.wait_for(handle.wait(), 5)).signal == 9
        lines = (await guest(runtime, counted))[1]
        await asyncio.sleep(0.3)
        assert (await guest(runtime, counted))[1] == lines

    asyncio.run(scenario())


def test_a_job_writes_its_log_and_exit_code(docker_runtimes):
    async def scenario():
        runtime = await started(docker_runtimes)
        await guest(runtime, "hostbox-job start j -- bash -c 'echo hi; exit 3'")
        wait = "cd /data/.hostbox/jobs/j; until [ -e exit ]; do sleep 0.02; done"
        _, output = await guest(runtime, f"{wait}; cat log exit")
        assert output == b"hi\n3\n"

    asyncio.run(scenario())


def in_the_engines_vm(line):
    run = ["docker", "run", "--rm", "--label", "hostbox.test=cgroup", "--privileged"]
    run += ["--pid=host", "--cgroupns=host", "--entrypoint", "sh"]
    argv = [*run, "hostbox-template-base", "-c", line]
    return subprocess.run(argv, check=True, capture_output=True, text=True).stdout


def test_a_guest_runs_under_the_cgroup_parent(docker_runtimes):
    # No dash in the name: systemd reads a dash as a level of slices.
    parent = f"hostboxtest{uuid4().hex}.slice"

    def make():
        runtime = docker_runtimes()
        runtime.cgroup_parent = parent
        return runtime

    async def scenario():
        runtime = await started(make)
        argv = ["docker", "inspect", "--format", "{{.State.Pid}}", "hostbox-m-a"]
        pid = subprocess.run(argv, check=True, capture_output=True, text=True).stdout
        found = in_the_engines_vm(f"cat /proc/{pid.strip()}/cgroup")
        assert found.startswith(f"0::/{parent}/")
        await runtime.destroy_instance("i-a")

    try:
        asyncio.run(scenario())
    finally:
        in_the_engines_vm(f"rmdir /sys/fs/cgroup/{parent} || true")


@pytest.mark.parametrize("lines", [
    "RUN ln -s data /spill\nVOLUME /spill",
    "RUN mkdir /a && ln -s /data /a/spill\nVOLUME /a/spill",
])  # fmt: skip
def test_an_image_tagged_by_hand_gets_no_machine_through_a_link(
    docker_runtimes, tmp_path, lines
):
    (tmp_path / "Dockerfile").write_text(f"FROM hostbox-template-base\n{lines}\n")
    tag = f"hostbox-contract-{uuid4().hex[:12]}:by-hand"
    built = ["docker", "build", "-q", "-t", tag, str(tmp_path)]
    digest = subprocess.run(built, check=True, capture_output=True, text=True).stdout

    async def refused():
        runtime = docker_runtimes()
        runtime.digest, way = digest.strip(), r"follow the link /a?/?spill onto"
        try:
            with pytest.raises(base.HostRefused, match=way):
                await started(lambda: runtime)
            assert await runtime.list_instances() == []
        finally:
            runtime.lose_every_instance()  # so the image can go

    try:
        asyncio.run(refused())
    finally:
        subprocess.run(["docker", "rmi", "--no-prune", tag], check=True)
