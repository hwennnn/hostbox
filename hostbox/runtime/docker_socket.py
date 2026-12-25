"""Speak the Docker Engine HTTP API over a Unix socket."""

import asyncio
import json
import os
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path

from hostbox.runtime.base import NotSent, RuntimeUnavailable

API = "1.44"


def find_docker_socket() -> str | None:
    env, home = os.environ, Path.home()
    paths = [env.get("DOCKER_SOCKET", ""), env.get("DOCKER_HOST", "")[7:]]
    paths += ["/var/run/docker.sock", f"{home}/.docker/run/docker.sock"]
    return next((path for path in paths if path and Path(path).exists()), None)


async def frames(
    reader: asyncio.StreamReader, cut_short=lambda: None
) -> AsyncIterator[tuple[str, bytes]]:
    while True:
        promised = 0
        try:
            header = await reader.readexactly(8)
            promised = int.from_bytes(header[4:], "big")
            data = await reader.readexactly(promised)
        except asyncio.IncompleteReadError as error:
            if promised or error.partial:
                cut_short()
            return
        except ConnectionError:
            if promised:
                cut_short()
            return
        yield "stderr" if header[0] == 2 else "stdout", data


class Engine:
    def __init__(self, socket: str | None = None) -> None:
        self.socket = socket

    async def request(
        self, method, path, body=None, attach=False, timeout=30, stream=False,
        bare=False,
    ):
        """`stream` answers the reader past the head, for an answer that goes on, such
        as the engine's events, and `bare` the head and the body's bytes."""
        tar, ahead = isinstance(body, bytes), attach or stream
        payload = body if tar else b"" if body is None else json.dumps(body).encode()
        upgrade = "1.1\r\nConnection: Upgrade\r\nUpgrade: tcp\r\nHost: x"
        version = upgrade if attach else "1.0"
        head = f"{method} /v{API}{path} HTTP/{version}\r\n"
        head += f"Content-Type: application/{'x-tar' if tar else 'json'}\r\n"
        head += f"Content-Length: {len(payload)}\r\n\r\n"
        writer = None
        try:
            async with asyncio.timeout(timeout):
                socket_path = self.socket or find_docker_socket() or ""
                reader, writer = await asyncio.open_unix_connection(socket_path)
                writer.write(head.encode() + payload)
                ending = reader.readuntil(b"\r\n\r\n") if ahead else reader.read()
                raw = await ending
            result = _response(method, path, raw, ahead, bare)
        except BaseException as error:
            # Close without waiting on a failed peer or masking cancellation.
            if writer is not None:
                with suppress(Exception):
                    writer.close()
            if isinstance(error, (OSError, asyncio.IncompleteReadError)):
                failed = NotSent if writer is None else RuntimeUnavailable
                raise failed(f"{method} {path}: {error!r}") from error
            raise
        if ahead:
            return reader, writer
        writer.close()
        return result


def _response(method: str, path: str, raw: bytes, ahead: bool, bare: bool):
    """Validate the response before a streaming caller takes the connection."""
    head, _, reply = raw.partition(b"\r\n\r\n")
    try:
        status = int(head.split()[1])
    except (IndexError, ValueError):
        said = f"{method} {path}: no answer {raw[:200]!r}"
        raise RuntimeUnavailable(said) from None
    if status >= 400 and (ahead or status not in (404, 409)):
        try:
            said = json.loads(reply)["message"] or f"HTTP {status}"
        except (ValueError, KeyError, TypeError):
            said = f"HTTP {status}"
        raise RuntimeUnavailable(said, f"{method} {path}: ", status)
    if ahead:
        return None
    if bare:
        return status, (head.decode(errors="replace"), reply)
    return status, json.loads(reply) if reply[:1] in (b"{", b"[") else None
