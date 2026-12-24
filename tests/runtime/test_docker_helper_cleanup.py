"""The copy helper owns its attached connection from handoff through output."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker import DockerRuntime


@pytest.mark.parametrize(
    "stage",
    [
        "create",
        "attach",
        "start",
        "read",
        "cancel-start",
        "cancel-read",
        "wait",
        "done",
        "nonzero",
    ],
)
@pytest.mark.parametrize("delete", ["ok", "fail", "cancel"])
def test_copy_writer_lifetime(stage, delete):
    async def scenario():
        blocked = asyncio.Event()
        failure = TimeoutError(stage)
        removal = RuntimeUnavailable("fictional private engine detail")
        writer = Mock()
        if stage in ("start", "read", "cancel-start", "cancel-read"):
            writer.close.side_effect = BrokenPipeError()
        deletes = []

        async def checkpoint(place):
            writer.close.assert_not_called()
            if stage == place:
                raise failure
            if stage == f"cancel-{place}":
                blocked.set()
                await asyncio.Future()

        async def read(size):
            await checkpoint("read")
            return await frames.readexactly(size)

        frames = asyncio.StreamReader()
        frames.feed_data(b"\x01\0\0\0\0\0\0\x02" + b"42")
        frames.feed_eof()

        async def request(method, path, body=None, attach=False):
            if method == "DELETE":
                deletes.append((path, writer.close.call_count, bool(runtime._copying)))
                if len(deletes) == 2:
                    if delete == "fail":
                        raise removal
                    if delete == "cancel":
                        deleting.set()
                        await asyncio.Future()
            elif path.startswith("/containers/create?"):
                await checkpoint("create")
            elif attach:
                await checkpoint("attach")
                return Mock(readexactly=read), writer
            elif path.endswith("/start"):
                await checkpoint("start")
            else:
                assert path.endswith("/wait")
                writer.close.assert_called_once_with()
                if stage == "wait":
                    raise failure
                return 200, {"StatusCode": int(stage == "nonzero")}

        runtime = DockerRuntime("test", Mock(request=request))
        runtime.list_templates = AsyncMock(return_value=["image"])
        runtime.plain = AsyncMock(return_value=[])
        deleting = asyncio.Event()
        task = asyncio.create_task(runtime._copy("source", "target", (0, 0)))
        if stage.startswith("cancel-"):
            await blocked.wait()
            task.cancel("stop copy")
        if delete == "cancel":
            await deleting.wait()
            task.cancel("stop deletion")
            with pytest.raises(asyncio.CancelledError, match="stop deletion"):
                await task
        elif stage.startswith("cancel-"):
            with pytest.raises(asyncio.CancelledError, match="stop copy") as caught:
                await task
        elif stage == "nonzero":
            with pytest.raises(
                RuntimeUnavailable, match="copy-target failed"
            ) as caught:
                await task
        elif stage == "done" and delete == "fail":
            with pytest.raises(RuntimeUnavailable) as caught:
                await task
            assert caught.value is removal
        elif stage == "done":
            assert await task == 42
        else:
            with pytest.raises(TimeoutError) as caught:
                await task
            assert caught.value is failure

        if delete == "fail" and stage != "done":
            assert caught.value.__notes__ == ["Docker copy helper removal also failed"]
        assert not runtime._copying
        cleanup = "/containers/copy-target?v=1&force=1"
        closes = int(stage not in ("create", "attach"))
        assert writer.close.call_count == closes
        assert deletes == [(cleanup, 0, False), (cleanup, closes, False)]

    async def bounded():
        await asyncio.wait_for(scenario(), 2)

    asyncio.run(bounded())
