"""Serve MCP requests over HTTP for the lifetime of a credential."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection

from hostbox.api.auth import (
    CALLER,
    ENDED,
    HOLDER,
    MCP,
    TOKEN_POLL_SECONDS,
    challenge,
    token_ended,
)
from hostbox.api.desktop import WAITS
from hostbox.api.errors import ApiError
from hostbox.api.exec import client_gone
from hostbox.api.limits import WITHIN
from hostbox.domain.errors import HttpErrorCode as Http

MIRRORED = ("mcp-protocol-version", "mcp-method", "mcp-name")
WAITING = ThreadPoolExecutor(2 * WAITS, "mcp-wait")  # those past WAITS are refused


class Leaves(list):
    """What ends a tool's requests. One added after its caller left runs at once:
    each side writes before it reads, so one of them sees the other."""

    left = False

    def add(self, leave) -> None:
        self.append(leave)
        if self.left:
            leave()

    def leave(self) -> None:
        self.left = True
        for leave in list(self):
            leave()


async def serve(request: Request) -> Response:
    """The token was checked, and the call logged, before this reads the body. Each
    tool calls hostboxd's own routes on the caller's token, so the scope rules there
    are the only ones."""
    token = CALLER.get()
    body = await request.body()
    value = request.headers["authorization"].removeprefix("Bearer ")
    url = "http://{}:{}".format(*request.scope["server"])
    within = {WITHIN: request.scope.get(WITHIN, "")}
    if host := request.headers.get("host"):  # The address a watch link names.
        within["Host"] = host
    leaves, scope = Leaves(), (token.scope.value, token.machine_id)
    mirrored = {k: request.headers[k] for k in MIRRORED if k in request.headers}
    call = request.app.state.mcp, url, value, within, *scope, mirrored, body, leaves
    if waits(body):  # on threads of their own, so a wait never holds another's
        work = asyncio.get_running_loop().run_in_executor(WAITING, *call)
    else:
        work = asyncio.ensure_future(run_in_threadpool(*call))
    gone = asyncio.ensure_future(client_gone(request))
    try:
        await asyncio.wait((work, gone), return_when=asyncio.FIRST_COMPLETED)
    finally:
        gone.cancel()
        left = not work.done()
        if left:
            work.cancel()
            leaves.leave()
    if left:
        return Response(status_code=204)
    answer, status = work.result()
    if answer is None:
        return Response(status_code=202)
    return JSONResponse(answer, status)


def waits(body: bytes) -> bool:
    """A desktop_status call that waits for a person."""
    with suppress(ValueError, AttributeError, TypeError):
        params = json.loads(body).get("params") or {}
        waited = (params.get("arguments") or {}).get("wait_seconds")
        return params.get("name") == "desktop_status" and bool(waited)
    return False


class Lapsing:
    """Outside the token check, so it ends a call at /mcp wherever it waits once
    its token ends: on its body, for a worker, in its tool, or on its answer. It
    answers 401 if nothing was sent yet, and otherwise breaks the connection."""

    def __init__(self, app, store) -> None:
        self.app, self.store = app, store

    async def lapsed(self, scope) -> None:
        while HOLDER not in scope:
            await asyncio.sleep(TOKEN_POLL_SECONDS)
        await token_ended(self.store, scope[HOLDER])

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http" or scope["path"] != MCP:
            return await self.app(scope, receive, send)
        started = []

        async def sending(message) -> None:
            started.append(1)
            await send(message)

        call = asyncio.ensure_future(self.app(scope, receive, sending))
        lapsed = asyncio.ensure_future(self.lapsed(scope))
        try:
            await asyncio.wait((call, lapsed), return_when=asyncio.FIRST_COMPLETED)
        finally:
            lapsed.cancel()
            call.cancel()
        await asyncio.wait((call,))
        if not call.cancelled():
            return call.result()
        if started:
            return None
        id = scope["state"]["id"]
        response = ApiError(Http.INVALID_KEY, ENDED).render(id)
        asked = challenge(HTTPConnection(scope))
        response.headers.update({"X-Request-Id": id, "WWW-Authenticate": asked})
        await response(scope, receive, send)
