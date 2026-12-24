"""Exercise the old log-only job layout using state built in the test directory."""

import asyncio
import pickle
from dataclasses import replace

import pytest

from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base
from hostbox.runtime.fake import COUNTER, JOBS, FakeRuntime

CAPS = Capabilities(True, False, False, False, 0)
SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "r", "sha256:t", 1, 256, base.NoNetwork(), {}, False
)
LOST = "job_0123456789ab"


async def job(runtime, *words):
    spec = base.ExecSpec(["hostbox-job", *words], "/", {}, None, "agent", 60)
    process = await runtime.exec("i-a", spec)
    assert (await process.wait()).exit_code == 0
    return process.stdout.decode()


async def remove_log(runtime, name):
    argv = ["rm", f"{JOBS}/{name}/log"]
    process = await runtime.exec("i-a", base.ExecSpec(argv, "/", {}, None, "agent", 60))
    assert (await process.wait()).exit_code == 0


def save_legacy(host, tmp_path):
    # The old helper never wrote locks or PIDs. Strip only the new metadata.
    for disk in [*host.disks.values(), *host.snapshots.values()]:
        vars(disk).pop("job_locks", None)
        for path in list(disk.files):
            if path.endswith(("/lock", "/pid")):
                del disk.files[path]
    (tmp_path / "host.pickle").write_bytes(pickle.dumps(host))


async def retry(runtime, name, status, output):
    expected = f"{name} {status}\n"
    assert await job(runtime, "status", name) == expected
    for _ in range(2):
        result = await job(runtime, "start", name, "--", "touch", "/data/replayed")
        assert result == expected
        assert await job(runtime, "logs", name, "10") == output
        assert "/data/replayed" not in runtime._host.disks["m-a"].files


def test_old_jobs_survive_restart_and_retries(tmp_path):
    async def scenario():
        old = FakeRuntime(CAPS, "ours")
        await old.ensure_disk("m-a", 1, None)
        await old.ensure_instance(SPEC)
        await job(old, "start", "done", "--", "echo", "saved")
        await job(old, "start", "live", "--", "bash", "-c", COUNTER)
        files = old._host.disks["m-a"].files
        files[f"{JOBS}/foo/log"] = b"unrelated"
        files[f"{JOBS}/{LOST}/log"] = b"unrelated"
        files[f"{JOBS}/{LOST}/exit"] = b"not an exit code"
        files[f"{JOBS}/live/log"] = b"before restart"
        save_legacy(old._host, tmp_path)
        for _ in range(2):
            seen = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
            assert await job(seen, "ls") == "done exited(0)\nlive running\n"
            await retry(seen, "live", "running", "before restart")
            await retry(seen, "done", "exited(0)", "saved\n")
            stray = ["hostbox-job", "start", "foo", "--", "touch", "/data/replayed"]
            spec = base.ExecSpec(stray, "/", {}, None, "agent", 60)
            refused = await seen.exec("i-a", spec)
            assert (await refused.wait()).exit_code == 44
            kept = seen._host.disks["m-a"].files
            assert kept[f"{JOBS}/foo/log"] == b"unrelated"
            assert f"{JOBS}/foo/lock" not in kept and "/data/replayed" not in kept

    asyncio.run(scenario())


def test_lost_job_survives_an_old_snapshot_and_a_second_restart(tmp_path):
    async def scenario():
        old = FakeRuntime(CAPS, "ours")
        await old.ensure_disk("m-a", 1, None)
        await old.ensure_instance(SPEC)
        await job(old, "start", LOST, "--", "bash", "-c", COUNTER)
        await old.destroy_instance("i-a")
        await old.save_snapshot("m-a", "snap")
        old._host.snapshots["snap"].files[f"{JOBS}/{LOST}/log"] = b"saved output"
        save_legacy(old._host, tmp_path)
        for source in (None, "snap"):
            seen = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
            if source:
                await seen.destroy_instance("i-a")
                await seen.remove_disk("m-a")
                await seen.ensure_disk("m-a", 1, source)
            await seen.ensure_instance(SPEC)
            again = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
            assert await job(again, "ls") == f"{LOST} lost\n"
            await retry(again, LOST, "lost", "saved output" if source else "")
            await remove_log(again, LOST)
            restarted = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
            await retry(restarted, LOST, "lost", "")

    asyncio.run(scenario())


def test_missing_pid_does_not_restart_a_running_job(tmp_path):
    async def scenario():
        runtime = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await runtime.ensure_disk("m-a", 1, None)
        await runtime.ensure_instance(SPEC)
        await job(runtime, "start", "live", "--", "bash", "-c", COUNTER)
        files = runtime._host.disks["m-a"].files
        del files[f"{JOBS}/live/pid"]
        del files[f"{JOBS}/live/log"]
        files[f"{JOBS}/{LOST}/log"] = b"not a job on a new disk"
        await retry(runtime, "live", "running", "")
        again = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert await job(again, "ls") == "live running\n"

    asyncio.run(scenario())


@pytest.mark.parametrize("suspended", [False, True])
def test_a_job_with_no_log_recovers_from_memory(tmp_path, suspended):
    async def scenario():
        old = FakeRuntime(CAPS, "ours")
        await old.ensure_disk("m-a", 1, None)
        await old.ensure_instance(SPEC)
        await job(old, "start", "live", "--", "bash", "-c", COUNTER)
        await remove_log(old, "live")
        await job(old, "start", "done", "--", "echo", "finished")
        await remove_log(old, "done")
        if suspended:
            await old.suspend_instance("i-a")
            await old.destroy_instance("i-a")
        save_legacy(old._host, tmp_path)
        restored = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        if suspended:
            await restored.ensure_instance(replace(SPEC, restore=True))
        assert await job(restored, "ls") == "done exited(0)\nlive running\n"
        await retry(restored, "done", "exited(0)", "")
        await retry(restored, "live", "running", "")
        again = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert await job(again, "kill", "live", "TERM") == "live exited(143)\n"
        await retry(again, "live", "exited(143)", "")

    asyncio.run(scenario())


def test_an_earlier_upgrade_left_a_lock_and_log_but_no_pid(tmp_path):
    async def scenario():
        old = FakeRuntime(CAPS, "ours")
        await old.ensure_disk("m-a", 1, None)
        await old.ensure_instance(SPEC)
        files = old._host.disks["m-a"].files
        files[f"{JOBS}/{LOST}/lock"] = b""
        files[f"{JOBS}/{LOST}/log"] = b"kept"
        files[f"{JOBS}/pending/lock"] = b""
        (tmp_path / "host.pickle").write_bytes(pickle.dumps(old._host))
        seen = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await remove_log(seen, LOST)
        again = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await retry(again, LOST, "lost", "")
        await job(again, "start", "pending", "--", "echo", "first")
        await retry(again, "pending", "exited(0)", "first\n")

    asyncio.run(scenario())
