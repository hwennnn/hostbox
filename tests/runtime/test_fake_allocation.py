"""Exercise large logical files without asking the host for a large buffer."""

import asyncio
from dataclasses import replace

import pytest
from test_fake_state import CAPS, SPEC, line

from hostbox.runtime import fake


@pytest.fixture(autouse=True)
def guard(monkeypatch):
    class Bounded(bytes):
        def __new__(cls, size):
            assert size <= 2**20, "eager allocation"
            return bytes(size)

    monkeypatch.setattr(fake, "bytes", Bounded, raising=False)


async def ready(gib, root=None):
    runtime = fake.FakeRuntime(CAPS, "ours", state_dir=root)
    await runtime.ensure_disk("m-a", gib, None)
    await runtime.ensure_instance(SPEC)
    return runtime


async def run(runtime, command, stdin=None):
    return await runtime.exec("i-a", replace(line(command), stdin=stdin))


@pytest.mark.parametrize("path", ["/data/file", "/tmp/file", "/run/file"])
def test_oversized_replacement_keeps_old_bytes(path):
    async def scenario():
        runtime = await ready(5)
        await run(runtime, f"echo old > {path}")
        for size in ("5121", "9" * 5000):
            failed = await run(runtime, f"fallocate -l {size}M {path}")
            assert (await failed.wait()).exit_code != 0
            assert b"No space left" in failed.stderr
            assert (await run(runtime, f"cat {path}")).stdout == b"old\n"

    asyncio.run(scenario())


def test_large_file_across_restarts_and_snapshot(tmp_path):
    async def scenario():
        runtime = await ready(5, tmp_path)
        await run(runtime, "echo old > /data/legacy")
        # Ordinary byte-backed disks and snapshots predate compact allocations.
        await runtime.destroy_instance("i-a")
        await runtime.save_snapshot("m-a", "old")
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await runtime.ensure_disk("m-b", 5, "old")
        await runtime.ensure_instance(replace(SPEC, machine_id="m-b"))
        assert (await run(runtime, "cat /data/legacy")).stdout == b"old\n"
        big = await run(runtime, "fallocate -l 5119M /data/big")
        assert (await big.wait()).exit_code == 0
        append = "cat >> /data/big"
        tail = b"x" * (2**20 - 4)
        accepted = await run(runtime, append, tail)
        assert (await accepted.wait()).exit_code == 0
        refused = await run(runtime, append, b"!")
        assert (await refused.wait()).exit_code != 0
        job = await run(runtime, "hostbox-job start full -- cat /data/big")
        assert b"No space left" in job.stderr
        assert (await run(runtime, "hostbox-job ls")).stdout == b""
        assert (await runtime.stats("i-a")).disk_used_bytes == 5 * 2**30
        await runtime.destroy_instance("i-a")
        assert await runtime.save_snapshot("m-b", "new") == 5 * 2**30
        assert (tmp_path / "host.pickle").stat().st_size < 3 * 2**20
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        await runtime.ensure_disk("m-c", 5, "new")
        await runtime.ensure_instance(replace(SPEC, machine_id="m-c"))
        read = await run(runtime, "cat /data/big")
        count = 0
        async for stream, chunk in read.output():
            if stream == "stdout":
                if count == 0:
                    first = chunk
                    assert first == bytes(2**20)
                elif count == 5119:
                    assert chunk == tail
                else:
                    assert chunk is first
                count += 1
        assert count == 5120

    asyncio.run(scenario())


def test_volatile_quota_and_cancelled_file_read():
    from hostbox.api import files
    from hostbox.api.exec import collect, stop
    from hostbox.runtime import guest_files

    async def scenario():
        runtime = await ready(5)
        await run(runtime, "fallocate -l 256M /tmp/big")
        assert (await runtime.stats("i-a")).mem_bytes == 256 * 2**20
        failed = await run(runtime, "fallocate -l 1M /run/other")
        assert b"No space left" in failed.stderr
        kept, cut = {"stdout": bytearray(), "stderr": bytearray()}, set()
        await collect(await run(runtime, "cat /tmp/big"), kept, cut)
        assert cut == {"stdout"} and kept["stdout"] == bytes(2**20)
        path = "/tmp/big"
        spec = replace(line(""), argv=guest_files.argv("read", path))
        handle = await runtime.exec("i-a", spec)
        shown, source, first = await files.opening(handle, path)
        assert shown["size"] == 256 * 2**20 and not first
        assert await anext(source) == ("stdout", bytes(2**20))
        await asyncio.wait_for(stop(handle), 2)
        assert await anext(source, None) is None
        assert await anext(handle.output(), None) is None

    asyncio.run(scenario())


def test_job_log_pages_and_quota():
    from base64 import b64decode

    async def scenario():
        runtime = await ready(5)
        await run(runtime, "fallocate -l 2048M /data/big")
        await run(runtime, "cat >> /data/big", b"end")
        start = "hostbox-job start {} -- cat /data/big"
        assert b"exited(0)" in (await run(runtime, start.format("a"))).stdout
        page = await run(runtime, f"hostbox-job logs a +{2048 * 2**20}")
        assert b64decode(page.stdout) == b"\0end"
        lines = await run(runtime, "hostbox-job logs a 10")
        assert len(lines.stdout) == 2**20 and lines.stdout.endswith(b"end")
        assert b"exited(1)" in (await run(runtime, start.format("b"))).stdout
        assert b"No space left" in (await run(runtime, "hostbox-job logs b 1")).stdout
        assert (await runtime.stats("i-a")).disk_used_bytes < 5 * 2**30

    asyncio.run(scenario())


def test_live_jobs_reserve_their_exit_bytes_until_killed(tmp_path):
    async def scenario():
        runtime = await ready(1, tmp_path)
        for name in ("a", "b"):
            started = await run(runtime, f"hostbox-job start {name} -- bash -c yes")
            assert b"running" in started.stdout
        await run(runtime, "fallocate -l 1023M /data/full")
        append = "cat >> /data/full"
        used = (await runtime.stats("i-a")).disk_used_bytes
        fill = b"x" * (2**30 - used - 8)
        assert (await run(runtime, append, fill)).status.exit_code == 0
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        for name in ("a", "b"):
            assert b"No space" in (await run(runtime, append, b"x")).stderr
            for _ in range(2):
                killed = await run(runtime, f"hostbox-job kill {name} TERM")
                assert b"exited(143)" in killed.stdout
        assert (await runtime.stats("i-a")).disk_used_bytes == 2**30
        assert (await runtime.stats("i-a")).pids == 1

    asyncio.run(scenario())


def test_bare_head_is_bounded_in_jobs_and_exec():
    from hostbox.api.exec import collect, stop

    async def scenario():
        runtime = await ready(1)
        start = "hostbox-job start a -- head -c 2M /dev/zero"
        assert b"exited(0)" in (await run(runtime, start)).stdout
        assert len((await run(runtime, "hostbox-job logs a 1")).stdout) == 2**20
        too_big = "hostbox-job start b -- head -c 5119M /dev/zero"
        assert b"exited(1)" in (await run(runtime, too_big)).stdout
        assert b"No space" in (await run(runtime, "hostbox-job logs b 1")).stdout
        read = await run(runtime, "head -c 5119M /dev/zero")
        kept, cut = {"stdout": bytearray(), "stderr": bytearray()}, set()
        await collect(read, kept, cut)
        assert cut == {"stdout"} and kept["stdout"] == bytes(2**20)
        read = await run(runtime, "head -c 5119M /dev/zero")
        source = read.output()
        assert await anext(source) == ("stdout", bytes(2**20))
        await asyncio.wait_for(stop(read), 2)
        assert await anext(source, None) is None

    asyncio.run(scenario())


def test_failed_job_start_can_retry_after_restart(tmp_path):
    async def scenario():
        runtime = await ready(1, tmp_path)
        start = "hostbox-job start a -- "
        huge = "head -c " + "9" * 5000 + "M /dev/zero"
        failed = await run(runtime, start + huge)
        assert failed.status.exit_code and failed.stderr
        assert (await run(runtime, huge)).status.exit_code
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert (await run(runtime, "hostbox-job ls")).stdout == b""
        assert (await runtime.stats("i-a")).disk_used_bytes == 0
        assert b"exited(0)" in (await run(runtime, start + "echo done")).stdout
        assert (await run(runtime, "hostbox-job logs a 1")).stdout == b"done\n"

    asyncio.run(scenario())


def test_failed_launch_keeps_existing_lock_but_no_process(tmp_path, monkeypatch):
    async def scenario():
        runtime = await ready(1, tmp_path)
        lock = f"{fake.JOBS}/retry/lock"
        await run(runtime, f"touch {lock}")
        launch = runtime._run

        def fail_after_launch(instance, spec):
            result = launch(instance, spec)
            if spec.argv == ["bash", "-c", "yes"]:
                raise RuntimeError("injected launch failure")
            return result

        monkeypatch.setattr(runtime, "_run", fail_after_launch)
        start = "hostbox-job start retry -- "
        with pytest.raises(RuntimeError, match="injected"):
            await run(runtime, start + "bash -c yes")
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert runtime._host.disks["m-a"].files == {lock: b""}
        assert (await runtime.stats("i-a")).pids == 1
        assert b"exited(0)" in (await run(runtime, start + "true")).stdout

    asyncio.run(scenario())


def test_legacy_job_without_exit_space_cannot_overrun_disk(tmp_path):
    async def scenario():
        runtime = await ready(1, tmp_path)
        await run(runtime, "hostbox-job start old -- bash -c yes")
        await run(runtime, "fallocate -l 1023M /data/full")
        # A previous runtime could spend the four bytes reserved for TERM.
        disk = runtime._host.disks["m-a"]
        disk.files["/data/rest"] = bytes(2**30 - sum(map(len, disk.files.values())))
        await runtime.stats("i-a")
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        kill = "hostbox-job kill old TERM"
        assert b"No space" in (await run(runtime, kill)).stderr
        assert (await runtime.stats("i-a")).disk_used_bytes == 2**30
        await run(runtime, "rm /data/rest")
        assert b"exited(143)" in (await run(runtime, kill)).stdout
        assert (await runtime.stats("i-a")).pids == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("free", [0, fake.EXIT_BYTES])
def test_legacy_missing_pid_preserves_space_for_exit(tmp_path, free):
    async def scenario():
        runtime = await ready(1, tmp_path)
        await run(runtime, "hostbox-job start old -- bash -c yes")
        await run(runtime, "fallocate -l 1023M /data/full")
        disk = runtime._host.disks["m-a"]
        folder = f"{fake.JOBS}/old"
        del disk.files[f"{folder}/pid"]
        del disk.files[f"{folder}/lock"]
        vars(disk).pop("job_locks")
        used = sum(map(len, disk.files.values()))
        disk.files["/data/rest"] = bytes(2**30 - used - free)
        await runtime.stats("i-a")

        restored = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        assert (await restored.stats("i-a")).disk_used_bytes == 2**30 - free
        assert f"{folder}/pid" in restored._host.disks["m-a"].files
        retry = await run(restored, "hostbox-job start old -- touch /data/replayed")
        assert b"old running" in retry.stdout
        assert "/data/replayed" not in restored._host.disks["m-a"].files
        kill = "hostbox-job kill old TERM"
        if not free:
            assert b"No space" in (await run(restored, kill)).stderr
            await run(restored, "rm /data/rest")
        assert b"exited(143)" in (await run(restored, kill)).stdout
        assert (await restored.stats("i-a")).disk_used_bytes <= 2**30

    asyncio.run(scenario())


def test_capture_skips_a_persisted_zero_suffix_but_keeps_stderr(tmp_path, monkeypatch):
    from hostbox.api.exec import collect

    def bounded_range(*args):
        for index, start in enumerate(range(*args)):
            assert index < 2, "capture kept walking discarded zero blocks"
            yield start

    async def scenario():
        runtime = await ready(5, tmp_path)
        await run(runtime, "fallocate -l 2048M /data/file")
        await run(runtime, "cat >> /data/file", b"end")
        await run(runtime, "hostbox-job start a -- cat /data/file")
        runtime = fake.FakeRuntime(CAPS, "ours", state_dir=tmp_path)
        monkeypatch.setattr(fake, "range", bounded_range, raising=False)
        for path in ("/data/file", f"{fake.JOBS}/a/log"):
            read = await run(runtime, f"cat {path}")
            read.stderr = b"diagnostic"
            kept, cut = {"stdout": bytearray(), "stderr": bytearray()}, set()
            await collect(read, kept, cut)
            assert kept == {"stdout": bytes(2**20), "stderr": b"diagnostic"}
            assert cut == {"stdout"}
        page = await run(runtime, f"hostbox-job logs a +{2048 * 2**20 + 1}")
        assert page.stdout == b"ZW5k"

    asyncio.run(scenario())


def test_job_tail_includes_the_last_bytes_of_an_appended_block():
    async def scenario():
        runtime = await ready(1)
        await run(runtime, "fallocate -l 1M /data/block")
        await run(runtime, "cat >> /data/block", b"end")
        await run(runtime, "hostbox-job start a -- cat /data/block")
        tail = await run(runtime, "hostbox-job logs a 1")
        assert len(tail.stdout) == 2**20 and tail.stdout.endswith(b"end")

    asyncio.run(scenario())
