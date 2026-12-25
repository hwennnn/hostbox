"""Run guest commands and return captured output or a stream of events."""

import asyncio
import json
import logging
import shlex
from codecs import getincrementaldecoder
from collections import Counter
from dataclasses import replace
from datetime import UTC, datetime
from time import monotonic

from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from hostbox.api import wire
from hostbox.api.auth import ENDED, acted, acting, caller_id, token_ended
from hostbox.api.egress import refused_since
from hostbox.api.errors import ApiError
from hostbox.api.lookup import find, ulid
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime.base import (
    EXEC_TOKEN,
    ExecHandle,
    ExecSpec,
    ExitStatus,
    NotSent,
    RuntimeUnavailable,
)

OUTPUT_CAP = STDIN_CAP = 2**20
COMMAND_CAP = 4096
CWD_CHECK_SECONDS = 10
PER_MACHINE, ON_HOST = 8, 32
PING_SECONDS = 15
MAY_HAVE_RUN = "the runtime stopped answering; the command may have run"
NOT_CHECKED = "the runtime stopped answering; the command did not start"


class Seats:
    def __init__(self) -> None:
        self.taken = Counter()

    def take(self, machine_id: t.MachineId) -> None:
        if self.taken[machine_id] >= PER_MACHINE or self.taken.total() >= ON_HOST:
            said = f"at most {PER_MACHINE} a machine and {ON_HOST} a host run at once"
            raise ApiError(Http.CONCURRENCY_LIMIT, said, True)
        self.taken[machine_id] += 1

    def give_back(self, machine_id: t.MachineId) -> None:
        self.taken -= Counter((machine_id,))


async def client_gone(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def drained(handle: ExecHandle) -> None:
    async for _ in handle.output():
        pass


async def stop(handle: ExecHandle) -> None:
    """Reads while it kills: the engine ends no exec behind unread output."""
    await asyncio.gather(handle.kill(), drained(handle))


class Attended:
    def __init__(self, request: Request, handle: ExecHandle, key: str) -> None:
        self.request, self.handle, self.key = request, handle, key
        self.state, self.caller = request.app.state, caller_id()

    def attend(self, pump) -> None:
        """Gives the command a task of its own, which no cancelled request can end."""
        work = asyncio.create_task(pump)
        self.leaving = asyncio.create_task(client_gone(self.request))
        self.lapsed = asyncio.create_task(token_ended(self.state.store, self.caller))
        self.ended = asyncio.create_task(self.see_out(work))
        self.state.running[self.key] = self

    async def outcome(self) -> ExitStatus:
        try:
            status = await asyncio.shield(self.ended)
        except asyncio.CancelledError:
            self.leaving.cancel()
            raise
        if self.lapsed.done() and not self.lapsed.cancelled():
            raise ApiError(Http.INVALID_KEY, ENDED)
        return status

    async def stop(self) -> None:
        self.leaving.cancel()
        await asyncio.wait({self.ended})

    async def see_out(self, work: asyncio.Task) -> ExitStatus:
        """Runs the pump to the command's end, or kills it when the client goes
        or its token ends."""
        try:
            await asyncio.wait(
                {work, self.leaving, self.lapsed}, return_when=asyncio.FIRST_COMPLETED
            )
            if work.done():
                work.result()
            else:
                work.cancel()
                await asyncio.wait({work})
                await stop(self.handle)
            return await self.handle.wait()
        finally:
            self.leaving.cancel()
            self.lapsed.cancel()
            del self.state.running[self.key]


def outcome(status: ExitStatus) -> str:
    if status.oom_killed:
        return "oom"
    if status.timed_out:
        return "timeout"
    return "nonzero" if status.exit_code else "ok"


class Run(Attended):
    def __init__(self, request: Request, handle: ExecHandle, row: t.Exec) -> None:
        super().__init__(request, handle, row.id)
        self.row, self.began = row, monotonic()

    async def see_out(self, work: asyncio.Task) -> ExitStatus:
        said = "error"
        try:
            status = await super().see_out(work)
            fields = {"exit_code": status.exit_code, "timed_out": status.timed_out}
            self.row = replace(self.row, **fields)
            said = outcome(status)
            return status
        finally:
            self.state.metrics.execs.labels(said).inc()
            self.state.seats.give_back(self.row.machine_id)
            took = int((monotonic() - self.began) * 1000)
            self.row = replace(self.row, duration_ms=took)
            row, at = self.row, datetime.now(UTC)
            await self.state.store.write(lambda tx: tx.end_exec(row, at), records=True)

    def ending(self, status: ExitStatus) -> dict[str, object]:
        return {
            "id": self.row.id, "exitCode": status.exit_code, "signal": status.signal,
            "timedOut": status.timed_out, "oomKilled": status.oom_killed,
            "durationMs": self.row.duration_ms,
        }  # fmt: skip


def exec_spec(body: wire.Exec, id: t.ExecId) -> ExecSpec:
    stdin = None if body.stdin is None else body.stdin.encode()
    argv = body.argv or ["bash", "-lc", "--", body.cmd]
    cwd = body.cwd or wire.HOME
    env = body.envs | {EXEC_TOKEN: id}
    return ExecSpec(argv, cwd, env, stdin, "agent", body.timeoutSeconds)


def record(machine: t.Machine, body: wire.Exec) -> t.Exec:
    command = shlex.join(body.argv) if body.argv else body.cmd
    return t.Exec(
        id=t.ExecId(f"ex_{ulid()}"), machine_id=machine.id,
        command=command.encode()[:COMMAND_CAP].decode(errors="ignore"),
        exit_code=None, timed_out=False, duration_ms=0,
        started_at=datetime.now(UTC),
    )  # fmt: skip


async def refuse_bad_cwd(state, instance_id: t.InstanceId, cwd: str) -> None:
    argv = ["test", "-d", cwd]
    spec = ExecSpec(argv, "/", {}, None, "agent", CWD_CHECK_SECONDS)
    try:
        handle = await state.runtime.exec(instance_id, spec)
        status = await before_the_token_ends(state, handle.wait(), handle)
    except RuntimeUnavailable as error:
        logging.warning("cwd check: %s", error.reason)
        raise ApiError(Http.HOST_UNAVAILABLE, NOT_CHECKED, True) from error
    if status.exit_code != 0:
        said = f"cwd: {cwd} is not a directory in this machine"
        raise ApiError(Http.BAD_REQUEST, said)


async def started(request: Request, machine: t.Machine, body: wire.Exec) -> Run:
    state = request.app.state
    state.seats.take(machine.id)
    try:
        if body.cwd is not None:
            await refuse_bad_cwd(state, machine.instance_id, body.cwd)
        row = record(machine, body)
        request.state.command = row.command
        # The writer wakes its askers in commit order, so the command is sent before
        # a revocation that commits after this check can answer.
        check = getattr(request.state, "check", None) or (lambda tx: None)
        begun = lambda tx: (check(tx), tx.begin_exec(row))  # noqa: E731
        await acted(state.store, begun, records=True)
        handle = await state.runtime.exec(machine.instance_id, exec_spec(body, row.id))
    except BaseException as error:
        state.seats.give_back(machine.id)
        if isinstance(error, RuntimeUnavailable):
            logging.warning("exec: %s", error.reason)
            state.metrics.execs.labels("error").inc()
            sent = not isinstance(error, NotSent)
            said = MAY_HAVE_RUN if sent else NOT_CHECKED
            raise ApiError(Http.HOST_UNAVAILABLE, said, not sent) from error
        raise
    return Run(request, handle, row)


async def before_the_token_ends(state, opened, handle: ExecHandle, request=None):
    """What opened gives, unless the token ends or the request's client leaves
    first: either kills the helper."""
    reading = asyncio.ensure_future(opened)
    lapsed = asyncio.ensure_future(token_ended(state.store, caller_id()))
    left = asyncio.ensure_future(client_gone(request) if request else lapsed)
    try:
        waits = {reading, lapsed, left}
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        if reading.done():
            return reading.result()
        reading.cancel()
        await asyncio.wait({reading})
        await stop(handle)
        if lapsed.done():
            raise ApiError(Http.INVALID_KEY, ENDED)
        raise ApiError(Http.BAD_REQUEST, "the client left before the guest answered")
    finally:
        reading.cancel()
        lapsed.cancel()
        left.cancel()


async def collect(handle: ExecHandle, kept: dict[str, bytearray], cut: set) -> None:
    # Pipe-backed commands must drain to completion. A runtime with stored
    # output can instead supply one extra byte per stream to detect truncation.
    prefix = getattr(handle, "output_prefix", None)
    output = prefix(OUTPUT_CAP + 1) if prefix is not None else handle.output()
    async for stream, data in output:
        room = OUTPUT_CAP - len(kept[stream])
        kept[stream] += data[:room]
        if len(data) > room:
            cut.add(stream)


def sse(name: str, data: str) -> str:
    return f"event: {name}\ndata: {data}\n\n"


async def feed(handle: ExecHandle, lines: asyncio.Queue) -> None:
    """Waits for each line to go, so a client that stops reading stops the guest."""
    utf8 = getincrementaldecoder("utf-8")
    decoders = {"stdout": utf8("replace"), "stderr": utf8("replace")}

    async def say(stream: str, data: bytes, final: bool = False) -> None:
        if text := decoders[stream].decode(data, final):
            lines.put_nowait(sse(stream, json.dumps({"data": text})))
            await lines.join()

    async for stream, data in handle.output():
        await say(stream, data)
    for stream in decoders:
        await say(stream, b"", True)


async def egress_told(run: Run, machine: t.Machine, status: ExitStatus) -> dict:
    """Only a failed exec on an allowlist machine reads the proxy's log, once."""
    if status.exit_code == 0 or machine.egress_mode is not t.EgressMode.ALLOWLIST:
        return {}
    refused = await refused_since(run.state.runtime, machine, run.row.started_at)
    return {"egressRefused": refused} if refused else {}


async def stream_to_the_end(run: Run, lines: asyncio.Queue, machine) -> None:
    try:
        status = await run.outcome()
        told = await egress_told(run, machine, status)
        last = sse("exit", json.dumps(run.ending(status) | told))
    except ApiError as error:
        last = sse("error", error.render(run.request.state.id).body.decode())
    except Exception as error:
        unavailable = isinstance(error, RuntimeUnavailable)
        logging.warning("exec: %r", error, exc_info=not unavailable)
        said = (Http.HOST_UNAVAILABLE, MAY_HAVE_RUN) if unavailable else (
            Http.INTERNAL, "a bug; see the log",
        )  # fmt: skip
        body = ApiError(*said).render(run.request.state.id).body.decode()
        last = sse("error", body)
    lines.put_nowait(last)
    lines.put_nowait(None)


async def sent(lines: asyncio.Queue):
    while True:
        try:
            line = await asyncio.wait_for(lines.get(), PING_SECONDS)
        except TimeoutError:
            yield ": ping\n\n"
            continue
        if line is None:
            return
        yield line
        lines.task_done()


def streamed(run: Run, machine: t.Machine) -> Response:
    lines = asyncio.Queue()
    run.attend(feed(run.handle, lines))
    run.streaming = asyncio.create_task(stream_to_the_end(run, lines, machine))
    return StreamingResponse(sent(lines), media_type="text/event-stream")


async def exec_machine(request: Request, id: str) -> Response:
    began = monotonic()
    body = wire.Exec.parse(await request.body())
    if body.stdin and len(body.stdin.encode()) > STDIN_CAP:
        raise ApiError(Http.TOO_LARGE, "stdin must be at most 1 MiB")
    with acting(request.app.state.store.read()) as tx:
        machine = find(tx, id)
    if machine.state is not t.MachineState.RUNNING:
        said = f"machine is {machine.state}; exec needs it running"
        raise ApiError(Http.MACHINE_NOT_RUNNING, said)
    run = await started(request, machine, body)
    request.app.state.metrics.exec_overhead.observe(monotonic() - began)
    if "text/event-stream" in request.headers.get("accept", ""):
        return streamed(run, machine)
    kept, cut = {"stdout": bytearray(), "stderr": bytearray()}, set()
    run.attend(collect(run.handle, kept, cut))
    try:
        status = await run.outcome()
    except RuntimeUnavailable as error:
        logging.warning("exec: %s", error.reason)
        raise ApiError(Http.HOST_UNAVAILABLE, MAY_HAVE_RUN) from error
    text = {name: data.decode(errors="replace") for name, data in kept.items()}
    told = await egress_told(run, machine, status)
    truncated = status.truncated or bool(cut)
    return JSONResponse(run.ending(status) | text | {"truncated": truncated} | told)
