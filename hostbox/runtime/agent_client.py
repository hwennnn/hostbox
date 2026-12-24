"""Exchange framed messages with the guest agent over vsock."""

import asyncio
import dataclasses
import json
import os
import struct
import time

from hostbox.runtime import base

EXEC, STDIN, KILL, OPEN_STREAM, STATS, CLOCK, RESEED = 1, 2, 3, 4, 5, 6, 7
KILL_TOKEN, STDOUT, STDERR, EXIT, STREAM_OPEN, STATS_RESULT = 8, 16, 17, 18, 19, 20
CLOCK_SET, RESEEDED, KILLED, SEED_BYTES, KILL_BOUND = 21, 22, 23, 64, 5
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


class NoClock(base.RuntimeUnavailable):
    """An agent that predates the clock frame closes on it without a word, and one that
    knows it always answers."""


class NoReseed(base.RuntimeUnavailable):
    """An agent that predates the reseed frame closes on it without a word."""


class NoKillToken(base.RuntimeUnavailable):
    """An agent that predates the kill_token frame closes on it without a word."""


def _silent(error: base.RuntimeUnavailable) -> bool:
    ended = error.__cause__
    silent = isinstance(ended, asyncio.IncompleteReadError) and not ended.partial
    return silent and ended.expected == HEADER.size


async def set_clock(connection: base.ByteStream, seconds: float = 5) -> int | None:
    """None once the guest's clock is set, or the guest's own clock in nanoseconds
    when its kernel refused the set."""
    request = frame(CLOCK, struct.pack(">q", time.time_ns()))
    try:
        reply = await call(connection, request, CLOCK_SET, seconds)
    except base.RuntimeUnavailable as error:
        if _silent(error):
            raise NoClock("the guest agent predates the clock frame") from error
        raise
    if len(reply) not in (0, 8):
        raise base.RuntimeUnavailable("guest agent sent a bad clock frame")
    return struct.unpack(">q", reply)[0] if reply else None


async def reseed(connection: base.ByteStream, seconds: float = 5) -> None:
    """Returns once the guest's kernel has credited fresh bytes from this host and
    reseeded its generator."""
    request = frame(RESEED, os.urandom(SEED_BYTES))
    try:
        reply = await call(connection, request, RESEEDED, seconds)
    except base.RuntimeUnavailable as error:
        if _silent(error):
            raise NoReseed("the guest agent predates the reseed frame") from error
        raise
    if len(reply) > 1 or reply == b"\0":
        raise base.RuntimeUnavailable("guest agent sent a bad reseed frame")
    if reply:
        why = os.strerror(reply[0])
        raise base.RuntimeUnavailable(f"the guest's kernel refused it: {why}")


async def kill_token(
    connection: base.ByteStream, token: str, seconds: float = KILL_BOUND + 2
) -> base.ExitStatus | None:
    """The exit of the command the agent started with this token, once the agent has
    killed its group and reaped it, or None when the agent runs no such command."""
    request = frame(KILL_TOKEN, token.encode())
    try:
        reply = await call(connection, request, KILLED, seconds)
    except base.RuntimeUnavailable as error:
        if _silent(error):
            raise NoKillToken("the agent predates the kill_token frame") from error
        raise
    if reply == b"\x01":
        raise base.RuntimeUnavailable(f"{token} still runs {KILL_BOUND} s after a kill")
    return parse_exit(reply) if reply else None
