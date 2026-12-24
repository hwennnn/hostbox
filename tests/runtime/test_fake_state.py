import asyncio
from dataclasses import replace

from hostbox import durable as durable_module
from hostbox.daemon import started_runtime
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base
from hostbox.runtime.fake import COUNTER, SCREEN, FakeRuntime

CAPS = Capabilities(True, False, False, False, 0)
SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "r", "sha256:t", 1, 256, base.NoNetwork(), {}, False
)


def line(text):
    return base.ExecSpec(["bash", "-c", text], "/", {}, None, "agent", 60)


def test_every_effect_is_on_disk_before_the_call_returns(tmp_path):
    def reopened():
        return FakeRuntime(CAPS, "ours", state_dir=tmp_path / "fake")

    async def scenario():
        runtime = reopened()
        await runtime.ensure_disk("m-a", 1, None)
        assert [d.machine_id for d in await reopened().list_disks()] == ["m-a"]

        await runtime.ensure_instance(SPEC)
        await (await runtime.exec("i-a", line("echo kept > /data/f"))).wait()
        await runtime.suspend_instance("i-a")
        seen = reopened()
        assert [i.machine_id for i in await seen.list_images()] == ["m-a"]
        assert [i.phase for i in await seen.list_instances()] == ["exited"]

        await runtime.destroy_instance("i-a")
        assert await reopened().list_instances() == []
        await runtime.ensure_instance(SPEC)
        read = await reopened().exec("i-a", line("cat /data/f"))
        assert [part async for part in read.output()][0] == ("stdout", b"kept\n")

    asyncio.run(scenario())


def test_append_at_quota_survives_restart_and_snapshot(tmp_path):
    async def scenario():
        runtime = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await runtime.ensure_disk("m-a", 1, None)
        await runtime.ensure_instance(SPEC)
        disk = runtime._host.disks["m-a"]
        # Share the immutable backing bytes, leaving exactly one byte free.
        block = bytes(2**20)
        for i in range(1023):
            disk.files[f"/data/fill-{i}"] = block
        disk.files["/data/file"] = block[:-1]
        append = replace(line("cat >> /data/file"), stdin=b"x")
        assert (await (await runtime.exec("i-a", append)).wait()).exit_code == 0
        assert (await runtime.stats("i-a")).disk_used_bytes == 2**30
        refused = await runtime.exec("i-a", replace(append, stdin=b"y"))
        assert (await refused.wait()).exit_code != 0
        assert b"No space left on device" in refused.stderr
        assert (tmp_path / "host.pickle").stat().st_size < 4 * 2**20

        reopened = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await reopened.destroy_instance("i-a")
        assert await reopened.save_snapshot("m-a", "snap") == 2**30
        await reopened.ensure_disk("m-b", 1, "snap")
        await reopened.ensure_instance(replace(SPEC, machine_id="m-b"))
        read = await reopened.exec("i-a", line("cat /data/file"))
        assert read.stdout == block[:-1] + b"x"
        assert await reopened.measure_disks() == {"m-a": 2**30, "m-b": 2**30}

    asyncio.run(scenario())


def test_a_command_that_ended_is_not_running_when_reloaded(tmp_path):
    async def scenario():
        runtime = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await runtime.ensure_disk("m-a", 1, None)
        await runtime.ensure_instance(SPEC)
        command = await runtime.exec("i-a", line(COUNTER))
        await command.kill()
        again = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert again._host.instances["i-a"].memory.running == {}

    asyncio.run(scenario())


def test_hostboxds_fake_keeps_no_record_of_its_calls(tmp_path, monkeypatch):
    """Only a test reads the record, and in hostboxd it grew with every call."""
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(tmp_path))
    runtime, _ = started_runtime("fake", {}, "ours")

    async def churn():
        for n in range(3):
            await runtime.ensure_disk(f"m-{n}", 1, None)
            await runtime.remove_disk(f"m-{n}")

    asyncio.run(churn())
    assert runtime.calls == []


def test_a_call_that_changes_nothing_writes_no_state(tmp_path, monkeypatch):
    """As a real runtime writes no record for an exec: each write is two syncs."""
    runtime, wrote = FakeRuntime(CAPS, "ours", state_dir=tmp_path), []
    monkeypatch.setattr(durable_module, "write", lambda path, data: wrote.append(data))

    async def scenario():
        await runtime.ensure_disk("m-a", 1, None)
        await runtime.ensure_instance(SPEC)
        made = len(wrote)
        await (await runtime.exec("i-a", line("true"))).wait()
        assert len(wrote) == made
        await runtime.destroy_instance("i-a")
        assert len(wrote) == made + 1

    asyncio.run(scenario())


def test_a_kept_fake_opens_a_viewer_and_keeps_no_connection(tmp_path):
    """Its state was pickled with the viewer's socket in it: every viewer a 500."""

    async def scenario():
        runtime = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await runtime.ensure_disk("m-a", 1, None)
        await runtime.ensure_instance(SPEC)
        runtime._host.instances["i-a"].memory.tmp[SCREEN] = b"4 3"
        reader, writer = await runtime.open_stream("i-a", base.VNC)
        assert await reader.readexactly(12) == b"RFB 003.008\n"
        again = FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert again._host.instances["i-a"].memory.viewers == []
        writer.close()

    asyncio.run(scenario())
