import asyncio
import dataclasses
import json
import struct

from hostbox.runtime import base

EXEC, STDIN, KILL, OPEN_STREAM, STATS = 1, 2, 3, 4, 5
STDOUT, STDERR, EXIT, STREAM_OPEN, STATS_RESULT = 16, 17, 18, 19, 20
HEADER = struct.Struct(">BI")
STATS_BODY = struct.Struct(">5q")
MAX_PAYLOAD = 1 << 20


def frame(kind: int, payload: bytes = b"") -> bytes:
    return HEADER.pack(kind, len(payload)) + payload


def parse_exit(payload: bytes) -> base.ExitStatus:
    if len(payload) != 3 or payload[1] > 64 or payload[2] > 3:
        raise base.RuntimeUnavailable("guest agent sent a bad exit frame")
    code, signal, flags = payload
    return base.ExitStatus(code, signal or None, bool(flags & 1), bool(flags & 2))


def parse_stats(payload: bytes) -> base.Stats:
    if len(payload) != STATS_BODY.size:
        raise base.RuntimeUnavailable("guest agent sent a bad stats frame")
    cpu, used, limit, pids, disk = STATS_BODY.unpack(payload)
    if min(cpu, used, limit, pids) < 0 or disk < -1:
        raise base.RuntimeUnavailable("guest agent sent a bad stats frame")
    return base.Stats(cpu / 1e6, used, limit, pids, None if disk < 0 else disk)


async def read_frame(
    reader: asyncio.StreamReader, kinds: tuple[int, ...] = (STDOUT, STDERR, EXIT)
) -> tuple[int, bytes]:
    try:
        kind, size = HEADER.unpack(await reader.readexactly(HEADER.size))
        if size > MAX_PAYLOAD or kind not in kinds:
            raise base.RuntimeUnavailable("guest agent sent a bad frame header")
        return kind, await reader.readexactly(size)
    except (OSError, EOFError) as error:
        raise base.RuntimeUnavailable("guest agent connection ended") from error


async def call(
    connection: base.ByteStream, request: bytes, reply: int, seconds: float
) -> bytes:
    connection[1].write(request)
    try:
        async with asyncio.timeout(seconds):
            return (await read_frame(connection[0], (reply,)))[1]
    except TimeoutError as error:
        raise base.RuntimeUnavailable("guest agent did not reply") from error


async def open_stream(
    connection: base.ByteStream, target: base.StreamTarget, seconds: float = 5
) -> base.ByteStream:
    request = frame(OPEN_STREAM, json.dumps(dataclasses.asdict(target)).encode())
    if await call(connection, request, STREAM_OPEN, seconds):
        raise base.RuntimeUnavailable("guest agent sent a bad stream frame")
    return connection


async def stats(connection: base.ByteStream, seconds: float = 5) -> base.Stats:
    return parse_stats(await call(connection, frame(STATS), STATS_RESULT, seconds))
