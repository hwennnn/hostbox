"""Engine connection ownership, with no Docker socket or daemon."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.runtime.base import NotSent, RuntimeUnavailable
from hostbox.runtime.docker_socket import Engine


@pytest.fixture
def peer(monkeypatch):
    reader = Mock(read=AsyncMock(), readuntil=AsyncMock())
    writer = Mock(wait_closed=AsyncMock())
    connect = AsyncMock(return_value=(reader, writer))
    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    return Engine("/fictional"), reader, writer


def test_connect_failure_is_not_sent(peer, monkeypatch):
    engine, _, writer = peer
    refused = ConnectionRefusedError()
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(side_effect=refused))
    with pytest.raises(NotSent) as caught:
        asyncio.run(engine.request("POST", "/start"))
    assert caught.value.__cause__ is refused
    writer.close.assert_not_called()


@pytest.mark.parametrize(
    ("stage", "error"),
    [
        ("write", BrokenPipeError()),
        ("read", TimeoutError()),
        ("read", ConnectionResetError()),
        ("readuntil", asyncio.IncompleteReadError(b"partial", 30)),
    ],
)
def test_failed_exchange_closes_once_and_keeps_the_cause(peer, stage, error):
    engine, reader, writer = peer
    getattr(writer if stage == "write" else reader, stage).side_effect = error
    with pytest.raises(RuntimeUnavailable) as caught:
        asyncio.run(engine.request("POST", "/start", attach=stage == "readuntil"))
    assert not isinstance(caught.value, NotSent)
    assert caught.value.__cause__ is error
    writer.close.assert_called_once_with()


@pytest.mark.parametrize("options", [{}, {"attach": True}, {"stream": True}])
@pytest.mark.parametrize("cancel", [False, True])
def test_blocked_read_closes_promptly_even_if_close_fails(peer, cancel, options):
    engine, reader, writer = peer

    async def scenario():
        reading = asyncio.Event()

        async def blocked(*args):
            reading.set()
            await asyncio.Event().wait()

        reader.read.side_effect = reader.readuntil.side_effect = blocked
        writer.close.side_effect = OSError("secondary cleanup failure")
        timeout = 30 if cancel else 0
        request = engine.request("GET", "/info", timeout=timeout, **options)
        task = asyncio.create_task(request)
        await reading.wait()
        if cancel:
            task.cancel("caller left")
            with pytest.raises(asyncio.CancelledError, match="caller left"):
                await task
        else:
            with pytest.raises(RuntimeUnavailable) as caught:
                await task
            assert isinstance(caught.value.__cause__, TimeoutError)

    asyncio.run(asyncio.wait_for(scenario(), 2))
    writer.close.assert_called_once_with()
    writer.wait_closed.assert_not_awaited()


@pytest.mark.parametrize(
    ("options", "raw", "error"),
    [
        ({"attach": True}, b"invalid\r\n\r\n", RuntimeUnavailable),
        ({"stream": True}, b"HTTP/1.1 404 Missing\r\n\r\n", RuntimeUnavailable),
        ({"attach": True}, b"HTTP/1.1 409 Conflict\r\n\r\n", RuntimeUnavailable),
        ({}, b"HTTP/1.0 500 Error\r\n\r\n{}", RuntimeUnavailable),
        ({}, b"HTTP/1.0 200 OK\r\n\r\n{", json.JSONDecodeError),
    ],
)
def test_bad_response_preserves_the_primary_exception(peer, options, raw, error):
    engine, reader, writer = peer
    reader.read.return_value = reader.readuntil.return_value = raw
    writer.close.side_effect = OSError("secondary cleanup failure")
    with pytest.raises(error):
        asyncio.run(engine.request("GET", "/info", **options))
    writer.close.assert_called_once_with()


@pytest.mark.parametrize("code", [200, 404, 409])
@pytest.mark.parametrize("bare", [True, False])
def test_buffered_return_closes_once(peer, code, bare):
    engine, reader, writer = peer
    head = f"HTTP/1.0 {code} Reply"
    reader.read.return_value = head.encode() + b'\r\n\r\n{"key":1}'
    result = asyncio.run(engine.request("GET", "/info", bare=bare))
    assert result == (code, (head, b'{"key":1}') if bare else {"key": 1})
    writer.close.assert_called_once_with()


@pytest.mark.parametrize("mode", ["attach", "stream"])
def test_success_transfers_the_open_connection_to_the_caller(peer, mode):
    engine, reader, writer = peer
    status = b"101 Switching Protocols" if mode == "attach" else b"200 OK"
    reader.readuntil.return_value = b"HTTP/1.1 " + status + b"\r\n\r\n"
    result = asyncio.run(engine.request("GET", "/events", **{mode: True}))
    assert result == (reader, writer)
    reader.readuntil.assert_awaited_once_with(b"\r\n\r\n")
    reader.read.assert_not_awaited()
    writer.close.assert_not_called()
    result[1].close()
    writer.close.assert_called_once_with()


def test_oversized_header_preserves_the_reader_error(peer):
    engine, reader, writer = peer
    error = asyncio.LimitOverrunError("header too long", 65536)
    reader.readuntil.side_effect = error
    writer.close.side_effect = RuntimeError("secondary cleanup failure")
    with pytest.raises(asyncio.LimitOverrunError) as caught:
        asyncio.run(engine.request("GET", "/events", stream=True))
    assert caught.value is error
    writer.close.assert_called_once_with()


def test_close_failure_after_success_is_still_reported(peer):
    engine, reader, writer = peer
    reader.read.return_value = b"HTTP/1.0 204 No Content\r\n\r\n"
    writer.close.side_effect = OSError("close failed")
    with pytest.raises(OSError, match="close failed"):
        asyncio.run(engine.request("DELETE", "/item"))
    writer.close.assert_called_once_with()
