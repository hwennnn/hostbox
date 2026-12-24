import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from test_exec_contract import served

from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.fake import FakeRuntime


@pytest.mark.parametrize("first", ["worker", "body", "reader", "audit", "cancel", "ok"])
def test_shutdown_finishes_before_reporting_errors(store, monkeypatch, first):
    async def scenario():
        app = served(store, Mock(spec=FakeRuntime), "sha256:b")
        state = app.state
        primary = RuntimeError(first)
        stopped = []
        workers = []
        cancelled_together = []
        owner = asyncio.current_task()

        async def worker():
            workers.append(asyncio.current_task())
            if first in ("worker", "body") and len(workers) == 1:
                raise primary if first == "worker" else ValueError("worker")
            try:
                await asyncio.Event().wait()
            finally:
                together = all(t.done() or t.cancelling() for t in workers)
                cancelled_together.append(together)

        async def stop(name):
            assert all(t.done() for t in workers)
            if name == "slow":
                if first == "cancel":
                    owner.cancel("during stop")
                await asyncio.sleep(0)
            stopped.append(name)
            if name == "fast" and first in ("worker", "body", "reader"):
                raise primary if first == "reader" else ValueError("reader")

        async def flush():
            assert not state.converger.lifespan_ended
            assert sorted(stopped) == ["fast", "slow"]
            if first != "ok":
                raise primary if first == "audit" else ValueError("flush")

        for service in (state.reaper, state.reconciler, state.sampler, state.batches):
            monkeypatch.setattr(service, "run", worker)
        monkeypatch.setattr(store, "keep_noted", AsyncMock(side_effect=flush))
        for name in ("fast", "slow"):
            state.running[name] = Mock(stop=lambda name=name: stop(name))
        before = asyncio.all_tasks()
        notes = []
        try:
            async with app.router.lifespan_context(app):
                assert not state.converger.lifespan_ended
                await asyncio.sleep(0)
                if first == "body":
                    raise primary
        except asyncio.CancelledError as error:
            assert first == "cancel" and error.args == ("during stop",)
        except RuntimeError as error:
            assert error is primary
            notes = getattr(error, "__notes__", [])
        else:
            assert first == "ok"
        assert len(workers) == 4 and all(t.done() for t in workers)
        assert sorted(stopped) == ["fast", "slow"]
        store.keep_noted.assert_awaited_once()
        assert state.converger.lifespan_ended
        assert all(cancelled_together)
        state.converger.admit_soon()
        assert not asyncio.all_tasks() - before
        if first in ("worker", "body", "reader"):
            assert "flush" in notes[-1]
        if first in ("worker", "body"):
            assert "reader" in notes[-2]

    asyncio.run(scenario())


def test_cancelled_startup_still_ends_lifespan(store, monkeypatch):
    async def scenario():
        app = served(store, Mock(spec=FakeRuntime), "sha256:b")
        cancel = asyncio.CancelledError("startup")
        app.state.runtime.list_templates = AsyncMock(side_effect=cancel)
        flush = AsyncMock(side_effect=OSError("audit"))
        monkeypatch.setattr(store, "keep_noted", flush)
        before = asyncio.all_tasks()
        with pytest.raises(asyncio.CancelledError) as caught:
            async with app.router.lifespan_context(app):
                pytest.fail("startup should have failed")
        assert caught.value is cancel
        store.keep_noted.assert_awaited_once()
        assert app.state.converger.lifespan_ended
        assert not asyncio.all_tasks() - before

    asyncio.run(scenario())


@pytest.mark.parametrize("stage", ["watch_prunes", "keep_policy", "policy", "ca"])
@pytest.mark.parametrize("failure", [OSError, ValueError])
def test_watcher_close_failure_preserves_shutdown(
    store, monkeypatch, tmp_path, stage, failure
):
    async def scenario():
        app = served(store, Mock(spec=FakeRuntime), "sha256:b")
        state = app.state
        reading, order, errors = asyncio.Event(), [], []
        nested = stage in ("policy", "ca")
        both = not nested or failure is ValueError

        async def block(*args):
            reading.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError as error:
                errors.append(error)
                raise

        def close(name):
            assert runtime.sending.locked() == (name == "inner")
            order.append(name)
            if name == "inner" or both:
                raise failure("private transport detail")

        events = Mock(readline=block), Mock(close=lambda: close("outer"))
        peer = Mock(readexactly=block), Mock(close=lambda: close("inner"))
        replies = [events]
        if stage == "policy":
            replies.append((200, {"State": {"Running": True}}))
        request = AsyncMock(side_effect=[*replies, AssertionError("reconnected")])
        runtime = DockerRuntime("t", Mock(request=request), authority=tmp_path / "ca")
        runtime._list = AsyncMock(return_value=[])
        runtime._attach = AsyncMock(return_value=peer)
        runtime._start = AsyncMock(return_value=("id", *peer))

        async def refresh():
            async with runtime.sending:
                if stage == "ca":
                    await runtime._authority()
                elif stage == "policy":
                    await runtime._send_policy()

        runtime._egress = refresh

        async def worker():
            try:
                watch = getattr(runtime, stage) if not nested else runtime.keep_policy
                await watch(again=0)
            except asyncio.CancelledError as cancelled:
                assert errors == [cancelled] and not cancelled.args
                notes = ["Docker attached stream close also failed"] if nested else []
                if both:
                    notes.append("Docker event stream close also failed")
                assert cancelled.__notes__ == notes
                order.append("cancelled")
                raise

        monkeypatch.setattr(state.reaper, "run", worker)
        for service in (state.reconciler, state.sampler, state.batches):
            monkeypatch.setattr(service, "run", AsyncMock())
        stop = AsyncMock(side_effect=lambda: order.append("stop"))
        state.running["reader"] = Mock(stop=stop)
        flush = AsyncMock(side_effect=lambda: order.append("flush"))
        monkeypatch.setattr(store, "keep_noted", flush)
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(reading.wait(), 2)
        assert request.await_count == len(replies)
        assert order == (["inner"] if nested else []) + [
            "outer", "cancelled", "stop", "flush"
        ]
        assert state.converger.lifespan_ended and not runtime.sending.locked()

    asyncio.run(scenario())


@pytest.mark.parametrize("fault", ["eof", "timeout"])
def test_policy_watcher_retries_after_ordinary_failure(fault, caplog):
    async def scenario():
        writer = Mock()
        events = Mock(readline=AsyncMock(return_value=b"")), writer
        replies = [events]
        if fault == "timeout":
            replies.append((200, {"State": {"Running": True}}))
        else:
            writer.close.side_effect = OSError("EOF close failed")
        request = AsyncMock(side_effect=[*replies, AssertionError("retry")])
        runtime = DockerRuntime("test", Mock(request=request))
        runtime._list = AsyncMock(return_value=[])
        inner = Mock()
        reader = Mock(readexactly=AsyncMock(side_effect=TimeoutError()))
        runtime._attach = AsyncMock(return_value=(reader, inner))

        async def refresh():
            if fault == "timeout":
                async with runtime.sending:
                    await runtime._send_policy()

        runtime._egress = refresh
        with pytest.raises(AssertionError, match="retry"):
            await runtime.keep_policy(again=0)
        assert request.await_args.kwargs == {"stream": True}
        writer.close.assert_called_once_with()
        if fault == "timeout":
            inner.close.assert_called_once_with()
        expected = "the proxy took no policy" if fault == "timeout" else "EOF close"
        assert expected in caplog.text
        assert not runtime.sending.locked()

    asyncio.run(asyncio.wait_for(scenario(), 2))


@pytest.mark.parametrize("stage", ["policy", "write", "write_eof", "frames"])
def test_attached_writer_failure(stage):
    async def scenario():
        runtime = DockerRuntime("test", Mock())
        writer = Mock()
        writer.close.side_effect = ValueError("secondary")
        reader = Mock(readexactly=AsyncMock(side_effect=TimeoutError()))
        runtime._start = AsyncMock(return_value=("id", reader, writer))
        if stage == "frames":
            with pytest.raises(RuntimeUnavailable, match="tool did not end"):
                await runtime._said("guest", ["tool"], "user")
        else:
            primary = OSError("primary")
            with pytest.raises(OSError) as caught:
                if stage == "policy":
                    runtime.engine.request = AsyncMock(
                        return_value=(200, {"State": {"Running": True}})
                    )
                    runtime._list = AsyncMock(return_value=[])
                    runtime._attach = AsyncMock(return_value=(reader, writer))
                    runtime._policy = Mock(side_effect=primary)
                    async with runtime.sending:
                        await runtime._send_policy()
                else:
                    getattr(writer, stage).side_effect = primary
                    await runtime._said("guest", ["tool"], "user")
            assert caught.value is primary
        writer.close.assert_called_once_with()

    asyncio.run(asyncio.wait_for(scenario(), 2))
