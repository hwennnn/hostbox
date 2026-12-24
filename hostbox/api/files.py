"""Inspect, stream and atomically replace files inside a guest."""

import asyncio
import logging
import posixpath
import re
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime
from stat import S_IMODE, S_ISDIR
from time import monotonic

from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.requests import ClientDisconnect

from hostbox.api import wire
from hostbox.api.auth import acting, refuse_to_act
from hostbox.api.errors import ApiError
from hostbox.api.exec import Attended, before_the_token_ends, collect, stop
from hostbox.api.lookup import find, ulid
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime import guest_files
from hostbox.runtime.base import ExecHandle, ExecSpec, ExitStatus, RuntimeUnavailable

CHUNK = 4 * 2**20
FILE_CAP = 2**30
TEXT_CAP = 256 * 2**10
ENTRY_CAP = 5000
OP_SECONDS = 30
READ_SECONDS = 3600
TOUCH_SECONDS = 30
HEAD_CAP = 64
LATEST_SECONDS = 253402300799
HEAD = re.compile(rb"([0-9a-f]{1,8}) ([0-9]{1,19}) (-?[0-9]{1,19})")
ENTRY = re.compile(
    rb"(.) ([0-7]{1,6}) ([0-9]{1,19}) (-?[0-9]{1,19})(?:\.[0-9]*)? (.+)", re.DOTALL
)
KINDS = {b"d": "dir", b"f": "file"}
NOT_DONE = "the runtime stopped answering; the file was not touched"
NO_ANSWER = "the guest did not answer in time"
UNSURE = (
    "the rename was sent and no clear answer came back; "
    "the file is the old one or the new one, so read it before writing again"
)
TOO_BIG = "a file upload is at most 1 GiB"
FULL = (b"No space left", b"Disk quota exceeded")
POURING = set()
S = t.MachineState
WAKE_HINTS = {
    S.STOPPED: "start it", S.SUSPENDED: "resume it",
    S.DELETING: "nothing is left", S.DELETED: "nothing is left",
}  # fmt: skip


def running(state, id: str) -> t.Machine:
    with acting(state.store.read()) as tx:
        machine = find(tx, id)
    if machine.state is t.MachineState.RUNNING:
        return machine
    hint = WAKE_HINTS.get(machine.state, "it is not running")
    said = f"machine is {machine.state}; {hint}"
    raise ApiError(Http.MACHINE_NOT_RUNNING, said)


def touch(state, machine: t.Machine) -> None:
    """Commits after every write asked for before it, so a stop the reaper decided
    on an older read finds the row moved on."""
    at = datetime.now(UTC)
    state.store.later(lambda tx: tx.touch(machine.id, at), records=True)


@asynccontextmanager
async def seated(state, machine: t.Machine):
    state.seats.take(machine.id)
    touch(state, machine)
    try:
        yield
    finally:
        state.seats.give_back(machine.id)
        touch(state, machine)


def lost(error: RuntimeUnavailable) -> ApiError:
    logging.warning("files: %s", error.reason)
    return ApiError(Http.HOST_UNAVAILABLE, NOT_DONE, True)


def refused(status: ExitStatus, path: str, said: bytes = b"") -> ApiError:
    if status.timed_out:
        return ApiError(Http.HOST_UNAVAILABLE, NO_ANSWER, True)
    match status.exit_code:
        case guest_files.MISSING:
            return ApiError(Http.NOT_FOUND, f"no file agent can read at {path}")
        case guest_files.SPECIAL:
            return ApiError(Http.NOT_A_FILE, f"{path} is not a regular file")
        case guest_files.NO_PARENT:
            folder = posixpath.dirname(path)
            return ApiError(Http.MISSING_PARENT, f"no directory {folder}; set parents")
        case guest_files.CANNOT if any(mark in said for mark in FULL):
            return ApiError(Http.NO_SPACE, f"the disk filled writing {path}")
        case guest_files.CANNOT:
            return ApiError(Http.BAD_REQUEST, f"path: agent cannot write {path}")
        case code:
            message = f"the guest's file helper ended with {code}"
            return ApiError(Http.HOST_UNAVAILABLE, message)


async def start(
    state, machine: t.Machine, args: tuple[str, ...], seconds: int,
    stdin: bytes | None = None,
) -> ExecHandle:  # fmt: skip
    argv, env = guest_files.argv(*args), {"LC_ALL": "C"}
    spec = ExecSpec(argv, "/", env, stdin, "agent", seconds)
    try:
        return await state.runtime.exec(machine.instance_id, spec)
    except RuntimeUnavailable as error:
        raise lost(error) from error


async def asked_of_guest(
    state, machine: t.Machine, path: str, *args: str, stdin: bytes | None = None
) -> bytes:
    handle = await start(state, machine, args, OP_SECONDS, stdin)
    kept, cut = {"stdout": bytearray(), "stderr": bytearray()}, set()

    async def collected() -> ExitStatus:
        await collect(handle, kept, cut)
        return await handle.wait()

    try:
        status = await before_the_token_ends(state, collected(), handle)
    except RuntimeUnavailable as error:
        raise lost(error) from error
    if status.exit_code:
        raise refused(status, path, bytes(kept["stderr"]))
    return bytes(kept["stdout"])


def moment(seconds: int) -> str:
    return wire.stamp(datetime.fromtimestamp(min(max(seconds, 0), LATEST_SECONDS), UTC))


def facts(line: bytes, path: str) -> dict[str, object]:
    found = HEAD.fullmatch(line)
    if found is None:
        raise ApiError(Http.HOST_UNAVAILABLE, "the guest sent a bad answer")
    bits = int(found[1], 16)
    return {
        "path": path, "type": "dir" if S_ISDIR(bits) else "file",
        "size": int(found[2]), "mode": f"{S_IMODE(bits):04o}",
        "modTime": moment(int(found[3])),
    }  # fmt: skip


def entries(folder: str, listing: bytes) -> list[dict[str, object]]:
    found = filter(None, map(ENTRY.fullmatch, listing.split(b"\0")[:-1]))
    shown = [
        {
            "path": posixpath.join(folder, name[5].decode(errors="replace")),
            "type": KINDS.get(name[1], "other"), "size": int(name[3]),
            "mode": f"{int(name[2], 8):04o}", "modTime": moment(int(name[4])),
        }
        for name in found
    ]  # fmt: skip
    return sorted(shown, key=lambda entry: entry["path"])[:ENTRY_CAP]


def text(data: bytes, size: int) -> str | None:
    try:
        return data.decode() if size <= TEXT_CAP else None
    except UnicodeDecodeError:
        return None


async def get_files(request: Request, id: str) -> Response:
    path, state = wire.query(request, wire.Listing).path, request.app.state
    machine = running(state, id)
    async with seated(state, machine):
        caps = str(TEXT_CAP), str(ENTRY_CAP)
        answer = await asked_of_guest(state, machine, path, "look", path, *caps)
    line, _, rest = answer.partition(b"\n")
    shown = facts(line, path)
    if shown["type"] == "dir":
        return JSONResponse(shown | {"entries": entries(path, rest), "content": None})
    return JSONResponse(shown | {"entries": None, "content": text(rest, shown["size"])})


async def opening(
    handle: ExecHandle, path: str
) -> tuple[dict[str, object], AsyncIterator, bytes]:
    stream, kept = handle.output(), bytearray()
    try:
        async with asyncio.timeout(OP_SECONDS):
            async for name, data in stream:
                kept += data if name == "stdout" else b""
                if b"\n" in kept or len(kept) > HEAD_CAP:
                    line, _, first = kept.partition(b"\n")
                    return facts(line, path), stream, bytes(first)
            status = await handle.wait()
    except TimeoutError as error:
        await stop(handle)
        raise ApiError(Http.HOST_UNAVAILABLE, NO_ANSWER, True) from error
    except ApiError:
        await stop(handle)
        raise
    except RuntimeUnavailable as error:
        raise lost(error) from error
    raise refused(status, path)


async def stdout_of(first: bytes, stream: AsyncIterator) -> AsyncIterator[bytes]:
    yield first
    async for name, data in stream:
        if name == "stdout":
            yield data


async def feed(state, machine, source, size: int, chunks: asyncio.Queue) -> None:
    """Waits for each chunk to go, so a client that stops reading stops the guest."""
    left, due = size, monotonic() + TOUCH_SECONDS
    async for data in source:
        data = data[:left]
        left -= len(data)
        if data:
            chunks.put_nowait(data)
            await chunks.join()
        if monotonic() > due:
            touch(state, machine)
            due = monotonic() + TOUCH_SECONDS


async def pour(request, machine, handle, source, size, seat, chunks) -> None:
    state, read = request.app.state, Attended(request, handle, f"file_{ulid()}")
    try:
        async with seat:
            read.attend(feed(state, machine, source, size, chunks))
            await read.outcome()
    except Exception as error:
        logging.warning("file read: %r", error)
    finally:
        chunks.put_nowait(None)


async def poured(chunks: asyncio.Queue) -> AsyncIterator[bytes]:
    while (data := await chunks.get()) is not None:
        yield data
        chunks.task_done()


async def read_content(request: Request, id: str) -> Response:
    path, state = wire.query(request, wire.FileRead).path, request.app.state
    machine = running(state, id)
    async with AsyncExitStack() as stack:
        await stack.enter_async_context(seated(state, machine))
        handle = await start(state, machine, ("read", path), READ_SECONDS)
        opened = opening(handle, path)
        shown, stream, first = await before_the_token_ends(
            state, opened, handle, request
        )  # fmt: skip
        seat = stack.pop_all()
    chunks, size = asyncio.Queue(), shown["size"]
    source = stdout_of(first, stream)
    work = pour(request, machine, handle, source, size, seat, chunks)
    task = asyncio.create_task(work)
    POURING.add(task)
    task.add_done_callback(POURING.discard)
    headers = {"Content-Length": str(size), "X-Content-Type-Options": "nosniff"}
    return StreamingResponse(
        poured(chunks), media_type="application/octet-stream", headers=headers
    )


async def upload(
    request: Request, machine: t.Machine, path: str, temporary: str
) -> int:
    state, size, held = request.app.state, 0, bytearray()

    async def land() -> None:
        refuse_to_act(state.store)
        await asked_of_guest(
            state, machine, path, "append", temporary, stdin=bytes(held)
        )
        held.clear()
        touch(state, machine)

    try:
        async for data in request.stream():
            size += len(data)
            if size > FILE_CAP:
                raise ApiError(Http.TOO_LARGE, TOO_BIG)
            held += data
            if len(held) >= CHUNK:
                await land()
    except ClientDisconnect as error:
        said = "the client left; the file was not touched"
        raise ApiError(Http.BAD_REQUEST, said) from error
    if held:
        await land()
    return size


async def commit(state, machine, path: str, temporary: str, mode: str) -> None:
    refuse_to_act(state.store)
    try:
        await asked_of_guest(state, machine, path, "commit", path, temporary, mode)
    except ApiError as error:
        if error.code is Http.HOST_UNAVAILABLE:
            raise ApiError(Http.HOST_UNAVAILABLE, UNSURE) from error
        raise


async def put_file(request: Request, id: str) -> Response:
    asked, state = wire.query(request, wire.FileWrite), request.app.state
    path = asked.path
    if int(request.headers.get("content-length", 0)) > FILE_CAP:
        raise ApiError(Http.TOO_LARGE, TOO_BIG)
    machine = running(state, id)
    folder, name = posixpath.split(path)
    if not name:
        raise ApiError(Http.NOT_A_FILE, f"{path} names a directory")
    temporary = posixpath.join(folder, f".hostbox-{ulid()}")
    parents = "true" if asked.parents else "false"
    async with seated(state, machine):
        await asked_of_guest(
            state, machine, path, "begin", path, folder, parents, temporary
        )
        try:
            size = await upload(request, machine, path, temporary)
            await commit(state, machine, path, temporary, asked.mode)
        except BaseException:
            with suppress(ApiError):
                await asked_of_guest(state, machine, path, "abort", temporary)
            raise
    return JSONResponse({"path": path, "size": size}, 201)
