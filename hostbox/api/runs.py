"""A batch of runs. Each run is the calls a client makes, through the API's own
handlers and as the batch's sender: a create, a wait, an exec, and a delete."""

import asyncio
import itertools
import json
import logging
import re
from base64 import b64decode, b64encode
from codecs import getincrementaldecoder
from collections import Counter
from datetime import UTC, datetime
from typing import Annotated, Self
from urllib.parse import urlencode

from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AfterValidator, Field, model_validator

from hostbox.api import files, routes, wire
from hostbox.api.audit import note
from hostbox.api.auth import (
    CALLER,
    EVERYTHING,
    acted,
    caller_id,
    refuse_past_limit,
    token_ended,
)
from hostbox.api.errors import ApiError
from hostbox.api.exec import exec_machine
from hostbox.api.lookup import FOUND, RUN, ulid
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.store.store import Refused

KEPT = 2**16
OPEN = ("queued", "running")
COUNTED = (*OPEN, "exited", "failed", "cancelled")
MACHINE = {"templateId", "vcpus", "memMiB", "persistentDiskGiB", "priority", "egress"}
COMMAND = {"cmd", "argv", "cwd", "stdin", "timeoutSeconds"}
SHOWN = ("exitCode", "signal", "timedOut", "oomKilled", "durationMs")
OUTPUT = ("stdout", "stderr", "files")
NOTHING = dict.fromkeys((*SHOWN, *OUTPUT, "error"), None)
NOTHING |= dict.fromkeys(("timedOut", "oomKilled", "truncated"), False)
LIGHT = {k: v for k, v in NOTHING.items() if k not in OUTPUT}
SAID = "'$.stdout', '$.stderr', '$.files'"
PAGE_BYTES = 8 * 2**20  # of results a page of output holds, past its first run
READ, WRITE = files.read_content, files.put_file
UNREAD = {"size": None, "base64": False, "truncated": False, "content": None}
SHRANK = {"code": Http.HOST_UNAVAILABLE, "message": "the file shrank as it was read"}
CUT = "hostboxd restarted under this run; its machine is deleted, its command not rerun"
INTERNAL = {"code": Http.INTERNAL, "message": "a bug; see the log"}
ENDED = "the token that sent this batch was revoked, expired, or removed"
DENIED = {"code": Http.PERMISSION_DENIED, "message": ENDED}
CLEAR_FOR = 120  # seconds a run waits for its machine to be deleted
LEFT = (
    "its machine {id} was not deleted: {said}. The reaper's rules stop it as any "
    "other, and `hostbox rm {id}` deletes it"
)
PING_SECONDS = 1
LAST = "SELECT coalesce(max(seq), 0) FROM runs WHERE batch_id = ?"
OPEN_ONE = "SELECT 1 FROM runs WHERE batch_id = ? AND state IN (?, ?) LIMIT 1"
DELETE = routes.lifecycle_route(t.OperationType.DELETE)
Envs = Annotated[dict[wire.EnvName, wire.GuestText], Field(max_length=64)]
Envs = Annotated[Envs, AfterValidator(wire.guest_names)]


class FileIn(wire.Body):
    path: wire.FilePath
    content: str
    base64: bool = False
    mode: str = Field("0644", pattern=r"^[0-7]{3,4}$")

    @model_validator(mode="after")
    def decodes(self) -> Self:
        try:
            self.bytes()
        except ValueError:
            raise ValueError("content is not base64") from None
        return self

    def bytes(self) -> bytes:
        data = self.content.encode()
        return b64decode(data, validate=True) if self.base64 else data


class Runs(wire.Exec):
    templateId: str = "base"
    vcpus: int | None = Field(None, ge=1)
    memMiB: int | None = Field(None, ge=256)
    persistentDiskGiB: int | None = Field(None, ge=1, le=100)
    priority: t.Priority = t.Priority.BATCH
    egress: wire.Egress | None = None
    inputs: list[Envs] = Field(min_length=1, max_length=1000)
    files: list[FileIn] = Field([], max_length=32)
    outputs: list[wire.FilePath] = Field([], max_length=8)


class Failed(Exception):
    """A refusal, or a failed operation: the run's error."""


def stamp() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def call(
    app, handler, method, path, body=None, *args, gone=None, by=None, query="",
    check=None, **headers,
):  # fmt: skip
    """A handler's answer to a request from a client that leaves once gone is set,
    in the trail as the middleware puts a client's, under by or the caller. An exec
    runs check in the commit that begins its command."""
    raw = body if isinstance(body, bytes) else json.dumps(body or {}).encode()
    sent = [{"type": "http.request", "body": raw}]

    async def receive() -> dict:
        if sent:
            return sent.pop()
        await (gone or asyncio.Event()).wait()
        return {"type": "http.disconnect"}

    headers = [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    request = Request({
        "type": "http", "app": app, "method": method, "path": path,
        "query_string": query.encode(), "headers": headers, "path_params": {},
        "state": {"check": check},
    }, receive)  # fmt: skip
    found, status, code = FOUND.set({}), 500, Http.INTERNAL
    try:
        answer = await handler(request, *args)
        status, code = answer.status_code, None
        streamed = isinstance(answer, StreamingResponse)
        return answer if streamed else json.loads(answer.body)
    except (ApiError, Refused) as error:
        status, code = error.code.status, error.code
        said = getattr(error, "message", str(error.code))
        raise Failed({"code": str(error.code), "message": said}) from None
    finally:
        note(request, status, code, by)
        FOUND.reset(found)


def uncancelled(id: str):
    def check(tx) -> None:
        sql = "SELECT cancelled_at FROM batches WHERE id = ?"
        if tx._conn.execute(sql, (id,)).fetchone()[0]:
            raise ApiError(Http.OPERATION_CONFLICT, "the batch was cancelled")

    return check


def kept(result: dict) -> dict:
    shown, cut = {k: result[k] for k in SHOWN}, result["truncated"]
    for name in ("stdout", "stderr"):
        cut |= len(data := result[name].encode()) > KEPT
        shown[name] = data[:KEPT].decode(errors="ignore")
    return shown | {"truncated": cut}


class Output(wire.Query):
    output: bool = False
    after: int = Field(-1, ge=-1, le=999)  # a batch has at most 1000 runs
    limit: int = Field(100, ge=1, le=100)


def run(r, empty: dict) -> dict:
    return {"index": r["idx"], "state": r["state"]} | empty | {
        "machineId": r["machine_id"], "startedAt": r["started_at"],
        "endedAt": r["ended_at"],
    } | json.loads(r["shown"] or "{}")  # fmt: skip


def view(tx, id: str, asked: Output | None = None) -> dict:
    """Each run's state and result, and with output a page of runs with theirs. For
    the owner and `all`, any batch, and for `own`, the batches it sent."""
    sql, q, token = "SELECT * FROM batches WHERE id = ?", tx._conn.execute, CALLER.get()
    batch = q(sql, (id,)).fetchone()
    if not batch or token and token.scope not in EVERYTHING and (
        token.id != batch["token_id"]
    ):  # fmt: skip
        raise ApiError(Http.NOT_FOUND, f"no batch {id}")
    ends = q("SELECT state, ended_at FROM runs WHERE batch_id = ?", (id,)).fetchall()
    counts = Counter(r["state"] for r in ends)
    if asked and asked.output:
        sql, empty = """SELECT * FROM (SELECT *, result AS shown,
            coalesce(sum(length(result)) OVER (ORDER BY idx), 0)
                - coalesce(length(result), 0) AS held
            FROM runs WHERE batch_id = ? AND idx > ?)
            WHERE held < ? ORDER BY idx LIMIT ?""", NOTHING
        args = (asked.after, PAGE_BYTES, asked.limit)
    else:
        sql = f"SELECT *, json_remove(result, {SAID}) AS shown FROM runs"
        sql, empty, args = f"{sql} WHERE batch_id = ? ORDER BY idx", LIGHT, ()
    rows = q(sql, (id, *args))
    return {
        "id": id, "state": "ended" if all(r["ended_at"] for r in ends) else "running",
        "tokenId": batch["token_id"], "createdAt": batch["created_at"],
        "cancelledAt": batch["cancelled_at"], "counts": {k: counts[k] for k in COUNTED},
        "runs": [run(r, empty) for r in rows],
    }  # fmt: skip


class Batches:
    def __init__(self, app) -> None:
        self.app, self.state, self.driving, self.gone = app, app.state, {}, {}
        self.creating = asyncio.Lock()

    async def run(self) -> None:
        """Drives each batch a stop left open, and ends every drive at a stop."""
        await self.state.reconciler.looked()
        with self.state.store.read() as tx:
            sql = "SELECT DISTINCT batch_id FROM runs WHERE state IN (?, ?)"
            [self.drive(id) for (id,) in tx._conn.execute(sql, OPEN).fetchall()]
        try:
            await asyncio.Event().wait()
        finally:
            [task.cancel() for task in self.driving.values()]
            await asyncio.gather(*self.driving.values(), return_exceptions=True)

    def drive(self, id: str) -> None:
        self.gone.setdefault(id, asyncio.Event())
        if id not in self.driving:
            self.driving[id] = asyncio.create_task(self.driven(id))
            self.driving[id].add_done_callback(lambda _: self.ended(id))

    def ended(self, id: str) -> None:
        self.driving.pop(id)
        self.gone.pop(id, None)

    def cancel(self, id: str) -> None:
        if event := self.gone.get(id):  # an ended batch has nothing to stop
            event.set()

    async def driven(self, id: str) -> None:
        """Runs as the batch's sender, within the slots and that token's machines."""
        window = self.state.host.budget.max_instances
        with self.state.store.read() as tx:
            batch = tx._conn.execute("SELECT * FROM batches WHERE id = ?", (id,))
            batch = batch.fetchone()
            sql = "SELECT idx, state FROM runs WHERE batch_id = ? AND state IN (?, ?)"
            runs = tx._conn.execute(sql, (id, *OPEN)).fetchall()
            token = (maker := batch["token_id"]) and tx.token_by_ref(maker)
            if token and token.scope is t.TokenScope.OWN:
                held = tx.count_machines_of(maker)
                window = min(window, max(token.max_machines - held, 1))
        CALLER.set(token or None)  # only live() lets a removed token's runs call
        if batch["cancelled_at"]:
            self.cancel(id)
        body, seats = Runs.model_validate_json(batch["body"]), asyncio.Semaphore(window)
        lapsed = asyncio.create_task(self.lapse(id, maker))
        try:
            async with asyncio.TaskGroup() as group:
                for idx, state in runs:
                    await seats.acquire()
                    group.create_task(self.one(id, body, idx, state, maker, seats))
        finally:
            lapsed.cancel()

    async def lapse(self, id: str, maker: t.TokenId | None) -> None:
        """The sender's token's end stops the batch as a cancel does."""
        await token_ended(self.state.store, maker)
        self.cancel(id)

    def live(self, maker: t.TokenId | None) -> bool:
        with self.state.store.read() as tx:
            return not maker or tx.token_live(maker, datetime.now(UTC))

    async def one(self, id: str, body: Runs, idx: int, was: str, maker, seats) -> None:
        """Never raises, so one run's end never ends another's."""
        ref, running = f"{id}/{idx}", "state = 'running', started_at = ?"
        RUN.set((id, idx))
        try:
            try:
                if was == "running":
                    raise Failed({"code": Http.HOST_UNAVAILABLE, "message": CUT})
                if not await self.set(id, idx, running, stamp(), only="queued"):
                    return  # cancelled
                if not self.live(maker):
                    raise Failed(DENIED)
                state, result = "exited", await self.ran(id, body, idx)
            except Failed as failed:
                state, result = "failed", {"error": failed.args[0]}
            except Exception:
                logging.exception("run %s", ref)
                state, result = "failed", {"error": INTERNAL}
            stopped = self.gone[id].is_set()
            if (stopped or state == "failed") and not self.live(maker):
                state, result = "failed", {"error": DENIED}  # however the end showed
            elif stopped:  # no file read for a run that did not finish
                state, result = "cancelled", result | {"files": None}
            machine = self.made(id, idx)
            if machine and (left := await self.clear(ref, machine)):
                state, result = "failed", result | {"error": left}
            ended = "state = ?, result = ?, ended_at = ?"
            ended += f", seq = coalesce(seq, ({LAST}) + 1)"  # its place in the ends
            await self.set(id, idx, ended, state, json.dumps(result), stamp(), id)
        except Exception:
            logging.exception("run %s stays open until hostboxd starts again", ref)
        finally:
            seats.release()

    async def ran(self, id: str, body: Runs, idx: int) -> dict:
        made = body.model_dump(mode="json", include=MACHINE, exclude_none=True)
        command = body.model_dump(mode="json", include=COMMAND, exclude_none=True)
        command["envs"] = body.envs | body.inputs[idx]
        made |= {"metadata": {"run": f"{id}/{idx}"}}  # for a person; nothing reads it
        async with self.creating:  # so the pool's queue has them in order
            made = await call(
                self.app, routes.create_machine, "POST", "/v1/machines", made,
                idempotency_key=f"{id}/{idx}",
            )  # fmt: skip
        machine = made["machineId"]  # the create's commit wrote it in the run's row
        operation = await self.settled(made["id"], gone := self.gone[id])
        if operation and (code := operation.error_code):
            raise Failed({"code": code, "message": operation.error_message or code})
        if gone.is_set():
            return {}
        path = f"/v1/machines/{machine}"
        for f in body.files:
            query = urlencode({"path": f.path, "parents": "true", "mode": f.mode})
            await call(
                self.app, WRITE, "PUT", f"{path}/files", f.bytes(), machine, query=query
            )  # fmt: skip
            if gone.is_set():
                return {}
        try:  # a cancel that commits before the command begins refuses it
            result = kept(await call(
                self.app, exec_machine, "POST", f"{path}/exec", command, machine,
                gone=gone, check=uncancelled(id),
            ))  # fmt: skip
        except Failed:
            if gone.is_set():
                return {}
            raise
        files = []
        for p in body.outputs:
            if gone.is_set():
                break
            files.append(await self.fetch(machine, p, gone))
        return result | {"files": files}

    async def fetch(self, machine: t.MachineId, path: str, gone) -> dict:
        """The file's first KEPT bytes, or why it could not be read. The read stops
        as a client's that leaves once it has them or the batch is cancelled."""
        done, query = asyncio.Event(), urlencode({"path": path})
        cancelled = asyncio.ensure_future(gone.wait())
        cancelled.add_done_callback(lambda _: done.set())
        try:
            return await self.read(machine, path, query, done)
        finally:
            cancelled.cancel()

    async def read(self, machine, path: str, query: str, done) -> dict:
        try:
            answer = await call(
                self.app, READ, "GET", f"/v1/machines/{machine}/files/content", None,
                machine, gone=done, query=query,
            )  # fmt: skip
        except Failed as failed:
            return {"path": path} | UNREAD | {"error": failed.args[0]}
        size, data = int(answer.headers["content-length"]), bytearray()
        try:
            async for chunk in answer.body_iterator:
                data += chunk[: KEPT - len(data)]
                if len(data) >= KEPT:
                    break
        finally:
            done.set()  # the read stops as a client's that leaves
            await answer.body_iterator.aclose()
        if len(data) < min(size, KEPT):
            return {"path": path} | UNREAD | {"error": SHRANK}
        data, coded, cut = bytes(data), False, size > KEPT
        try:  # text cut within a character drops that character's start
            content = getincrementaldecoder("utf-8")().decode(data, not cut)
        except UnicodeDecodeError:
            content, coded = b64encode(data).decode(), True
        return {
            "path": path, "size": size, "base64": coded, "truncated": cut,
            "content": content, "error": None,
        }  # fmt: skip

    def made(self, id: str, idx: int) -> t.MachineId | None:
        """The machine the run's create made, which that create's commit named."""
        with self.state.store.read() as tx:
            sql = "SELECT machine_id FROM runs WHERE batch_id = ? AND idx = ?"
            return tx._conn.execute(sql, (id, idx)).fetchone()[0]

    def machine(self, id: t.MachineId) -> t.Machine | None:
        with self.state.store.read() as tx:
            return tx.machine(id)

    async def settled(self, id: t.OperationId, gone=None) -> t.Operation | None:
        """The operation once it ends, or None once gone is set first."""
        gone = gone or asyncio.Event()
        while not gone.is_set():
            with self.state.store.read() as tx:
                if (operation := tx.operation(id)).state in routes.ENDED:
                    return operation
            waits = gone.wait(), self.state.store.moves(id, 1)
            waits = [asyncio.create_task(wait) for wait in waits]
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            [wait.cancel() for wait in waits]
        return None

    async def clear(self, ref: str, id: t.MachineId) -> dict | None:
        """Deletes the run's machine as the owner, and waits until it is gone, for at
        most CLEAR_FOR seconds. Past them, or on a bug, the run's error says so, and
        the machine is left to the reaper's rules."""
        said, code, by = None, Http.HOST_UNAVAILABLE, CALLER.get()
        sender = CALLER.set(None)
        try:
            async with asyncio.timeout(CLEAR_FOR):
                for tries in itertools.count():
                    if not (m := self.machine(id)) or m.state is t.MachineState.DELETED:
                        return None
                    key, path = f"{ref}/delete/{tries}", f"/v1/machines/{id}"
                    try:
                        await self.settled((await call(
                            self.app, DELETE, "DELETE", path, None, id,
                            by=by, idempotency_key=key, x_confirm_delete=id,
                        ))["id"])  # fmt: skip
                    except Failed as failed:  # sent again until the time is up
                        said, code = failed.args[0]["message"], failed.args[0]["code"]
                        await asyncio.sleep(1)
        except TimeoutError:
            said = f"{said or 'the delete did not end'}; gave up after {CLEAR_FOR} s"
        except Exception:
            logging.exception("run %s: the delete of %s", ref, id)
            said, code = "a bug; see the log", Http.INTERNAL
        finally:
            CALLER.reset(sender)
        message = LEFT.format(id=id, said=said)
        logging.warning("run %s: %s", ref, message)
        return {"code": code, "message": message}

    async def set(self, id: str, idx: int, columns: str, *values, only=None) -> int:
        sql = f"UPDATE runs SET {columns} WHERE batch_id = ? AND idx = ?"
        sql, args = f"{sql} AND state = coalesce(?, state)", (*values, id, idx, only)

        def step(tx) -> int:
            tx.moved.add(id)  # wakes the batch's streams
            return tx._conn.execute(sql, args).rowcount

        return await self.state.store.write(step)


async def start_runs(request: Request) -> Response:
    raw, state = await request.body(), request.app.state
    body = Runs.parse(raw)
    templates = await routes.refresh_templates(state)
    routes.chosen(templates, body.templateId, state.runtime.kind)

    def answer(tx, _: datetime) -> tuple[None, int, dict]:
        refuse_past_limit(tx)
        id, sql = f"bt_{ulid()}", "INSERT INTO batches VALUES (?, ?, ?, ?, NULL)"
        tx._conn.execute(sql, (id, caller_id(), raw.decode(), stamp()))
        sql = "INSERT INTO runs (batch_id, idx, state) VALUES (?, ?, 'queued')"
        tx._conn.executemany(sql, [(id, i) for i in range(len(body.inputs))])
        return None, 202, view(tx, id)

    response = await routes.keyed(request, raw, answer)
    id = json.loads(response.body)["id"]
    request.state.noted = lambda: state.batches.drive(id)  # after its own entry
    return response


async def get_runs(request: Request, id: str) -> Response:
    asked = wire.query(request, Output)
    with request.app.state.store.read() as tx:
        return JSONResponse(view(tx, id, asked))


async def cancel_runs(request: Request, id: str) -> Response:
    """Queued runs end now, and each running command is killed as a client that
    leaves an exec kills it."""
    state, at = request.app.state, stamp()

    def step(tx) -> dict:
        view(tx, id)
        sql = """UPDATE batches SET cancelled_at = coalesce(cancelled_at, ?)
                 WHERE id = ? AND EXISTS (
                     SELECT 1 FROM runs WHERE batch_id = id AND state IN (?, ?))"""
        tx._conn.execute(sql, (at, id, *OPEN))
        sql = "SELECT idx FROM runs WHERE batch_id = ? AND state = 'queued'"
        queued = tx._conn.execute(f"{sql} ORDER BY idx", (id,)).fetchall()
        last = tx._conn.execute(LAST, (id,)).fetchone()[0]
        sql = "UPDATE runs SET state = 'cancelled', ended_at = ?, seq = ? WHERE "
        tx._conn.executemany(f"{sql} batch_id = ? AND idx = ?", [
            (at, seq, id, idx) for seq, (idx,) in enumerate(queued, last + 1)
        ])  # fmt: skip
        tx.moved.add(id)
        return view(tx, id)

    # Set in commit order, before any later commit's writer resumes.
    shown = await acted(state.store, step, lambda _: state.batches.cancel(id))
    return JSONResponse(shown, 202)


def after(request: Request) -> int:
    given = request.headers.get("last-event-id", "0")
    if not re.fullmatch("[0-9]{1,4}", given) or int(given) > 1000:
        said = "Last-Event-ID must be an id the stream sent"
        raise ApiError(Http.BAD_REQUEST, said)
    return int(given)


async def ends(store, id: str, seq: int, caller: t.Token | None):
    """Each run's end after seq, in the order they ended, then the batch's. A
    commit that moves the batch wakes it."""
    sql = f"SELECT *, json_remove(result, {SAID}) AS shown FROM runs"
    sql += " WHERE batch_id = ? AND seq > ? ORDER BY seq"
    while True:
        with store.watching(id) as moved:
            with store.read() as tx:
                if caller and not tx.token_live(caller.id, datetime.now(UTC)):
                    return
                rows = tx._conn.execute(sql, (id, seq)).fetchall()
                going = tx._conn.execute(OPEN_ONE, (id, *OPEN)).fetchone()
                batch = None if going else view(tx, id)
            for r in rows:
                seq = r["seq"]
                yield f"id: {seq}\nevent: run\ndata: {json.dumps(run(r, LIGHT))}\n\n"
            if batch:
                batch.pop("runs")
                yield f"event: ended\ndata: {json.dumps(batch)}\n\n"
                return
            await asyncio.wait([moved], timeout=PING_SECONDS)
            if not moved.done():
                yield ": ping\n\n"


async def run_ends(request: Request, id: str) -> Response:
    store, seq = request.app.state.store, after(request)
    with store.read() as tx:
        view(tx, id)
    events = ends(store, id, seq, CALLER.get())
    return StreamingResponse(events, media_type="text/event-stream")


RUNS = (
    ("POST", "/v1/runs", start_runs), ("GET", "/v1/runs/{id}", get_runs),
    ("DELETE", "/v1/runs/{id}", cancel_runs),
    ("GET", "/v1/runs/{id}/events", run_ends),
)  # fmt: skip
