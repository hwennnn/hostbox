"""Assemble the API and manage background tasks over its lifetime."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, Request, Response
from starlette.exceptions import HTTPException

from hostbox.api.audit import note
from hostbox.api.auth import (
    MCP,
    PUBLIC,
    admit,
    admitted,
    challenge,
    jar,
    note_use,
    owner_token,
    refuse_an_ended_answer,
)
from hostbox.api.errors import ApiError
from hostbox.api.exec import Seats
from hostbox.api.host import Host
from hostbox.api.journal import Logged
from hostbox.api.limits import FAILED, BodyCap, Limits, Release, unended
from hostbox.api.lookup import FOUND
from hostbox.api.mcp import Lapsing, serve
from hostbox.api.oauth import OAUTH
from hostbox.api.pair import Pairing
from hostbox.api.ports import PORT, SCREEN, port_stream, vnc_stream
from hostbox.api.routes import ROUTES, refresh_templates, ulid
from hostbox.api.runs import RUNS, Batches
from hostbox.desktop.control import Controls
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.engine.converger import Converger
from hostbox.engine.firewall import Firewall
from hostbox.engine.holders import keep_held
from hostbox.engine.orphans import kill_orphans
from hostbox.engine.reaper import Reaper
from hostbox.engine.reconciler import TICK_SECONDS, Reconciler
from hostbox.engine.sampler import Sampler
from hostbox.store.store import WROTE, Refused

SAID = {
    Http.IDEMPOTENCY_CONFLICT: "this Idempotency-Key was used for a different request",
    Http.NAME_TAKEN: "this name is taken",
    Http.OPERATION_CONFLICT: "another operation is active on this machine",
}


async def after_the_first_look(reconciler: Reconciler) -> None:
    """After a reboot the rows say running for guests that are gone, until the
    reconciler's first look. Every request but the public ones waits for it."""
    if not await reconciler.looked():
        why = reconciler.unlisted or "its first listing has not finished"
        said = f"hostboxd cannot list the runtime yet: {why}"
        raise ApiError(Http.HOST_UNAVAILABLE, said, True, retry_after=1)


class Durable:
    """An answer goes out only once what its request committed is on the disk. A
    request that wrote nothing, a read or /healthz, never waits for a sync."""

    def __init__(self, app, store) -> None:
        self.app, self.store = app, store

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        mark = [0]

        async def sending(message) -> None:
            if message["type"] == "http.response.start" or not message.get(
                "more_body"
            ):
                await self.store.flush(mark[0])
            await send(message)

        reset = WROTE.set(mark)
        try:
            await self.app(scope, receive, sending)
        finally:
            WROTE.reset(reset)


async def keep_listing(state) -> None:
    """A read of machines answers from the listing held, so a build made while
    hostboxd runs counts within a tick and an engine that hangs stalls no read."""
    while True:
        await asyncio.sleep(TICK_SECONDS)
        await refresh_templates(state)


def create_app(
    store, runtime, host: Host, token: str,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    token_file: Path | None = None,
    mcp: Callable | None = None,
    port: int = 8817,
    firewall: Firewall | None = None,
) -> FastAPI:  # fmt: skip
    converger = Converger(store, runtime, host.budget)
    converger.unwalled = lambda: app.state.firewall and app.state.firewall.down
    reconciler = Reconciler(store, runtime, converger, now=now)
    reaper = Reaper(store, runtime, converger, now=now, unsure=reconciler.unsure)
    sampler = Sampler(store, runtime, reconciler, converger.metrics, now=now)

    async def start(ticking):
        with store.read() as tx:
            orphans = tx.open_execs()
        converger.recover()
        await refresh_templates(app.state)
        tasks = (
            reaper.run(), reconciler.run(), sampler.run(), keep_listing(app.state),
            kill_orphans(store, runtime, orphans), app.state.batches.run(),
        )  # fmt: skip
        if hasattr(runtime, "hold_volumes"):  # Docker's alone
            holds = runtime.hold_templates, runtime.hold_volumes
            tasks += tuple(keep_held(hold, runtime.until_pruned) for hold in holds)
            tasks += (runtime.keep_policy(), runtime.watch_prunes())
        if app.state.firewall:
            tasks += (app.state.firewall.run(),)
        ticking.extend(asyncio.create_task(task) for task in tasks)

    async def shutdown(ticking, errors):
        for task in ticking:
            task.cancel()
        await asyncio.gather(*ticking, return_exceptions=True)
        for task in ticking:
            if not task.cancelled() and (error := task.exception()) is not None:
                errors.append(error)

        async def stop(run):
            await run.stop()

        readers = [stop(run) for run in app.state.running.values()]
        results = await asyncio.gather(*readers, return_exceptions=True)
        errors.extend(e for e in results if isinstance(e, BaseException))
        try:
            await store.keep_noted()
        except BaseException as error:
            errors.append(error)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        ticking, errors = [], []
        converger.lifespan_ended = False
        try:
            await start(ticking)
            yield
        except BaseException as error:
            errors.append(error)
        finally:
            # Cancellation must not leave the shutdown task running after exit.
            cleanup = asyncio.create_task(shutdown(ticking, errors))
            try:
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError as error:
                        errors.append(error)
                cleanup.result()
            finally:
                converger.lifespan_ended = True
        if errors:
            for secondary in errors[1:]:
                errors[0].add_note(f"Also during shutdown: {secondary!r}")
            raise errors[0]

    app = FastAPI(
        lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None,
        redirect_slashes=False,
    )  # fmt: skip
    app.state.store, app.state.runtime = store, runtime
    app.state.converger, app.state.reaper = converger, reaper
    app.state.reconciler, app.state.metrics = reconciler, converger.metrics
    app.state.sampler, app.state.firewall = sampler, firewall
    app.state.host, app.state.now = host, now
    app.state.loopback, app.state.names = admitted(port, host.allowed_hosts)
    app.state.pairing, app.state.token, app.state.grants = Pairing(), token, {}
    app.state.cookie, app.state.link = jar(store.meta.install_id)
    app.state.token_file, app.state.token_seen = token_file, None
    app.state.templates, app.state.templates_at = (), 0.0
    app.state.seats, app.state.running = Seats(), {}
    app.state.tickets, app.state.controls, app.state.links = {}, Controls(), {}
    app.state.limits, app.state.batches = (limits := Limits()), Batches(app)
    for method, path, handler in (*ROUTES, *RUNS, *OAUTH):
        app.add_api_route(path, handler, methods=[method])
    app.add_api_websocket_route(PORT, port_stream)
    app.add_api_websocket_route(SCREEN, vnc_stream)
    app.state.mcp = mcp
    if mcp:
        app.add_api_route(MCP, serve, methods=["POST"])

    @app.exception_handler(HTTPException)
    async def no_route(request: Request, error: HTTPException):
        if request.url.path == MCP and error.status_code == 405:
            return Response(status_code=405, headers={"Allow": "POST"})
        said = f"no route {request.method} {request.url.path}"
        request.state.code = Http.NOT_FOUND
        return ApiError(Http.NOT_FOUND, said).render(request.state.id)

    app.add_middleware(BodyCap)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        id = request.state.id = f"req_{ulid()}"
        code, _ = None, FOUND.set({})
        try:
            try:
                admit(request, owner_token(app.state), limits.hold)
            except ApiError as error:
                if error.code not in FAILED:
                    raise
                raise limits.failed(request, error) from None
            finally:
                note_use(request)
            if (request.method, request.url.path) not in PUBLIC:
                await after_the_first_look(reconciler)
            response = await call_next(request)
            # The wait for the disk comes first, so a token that ended during it
            # still ends this answer.
            await store.flush((WROTE.get() or [0])[0])
            refuse_an_ended_answer(request)
        except ApiError as error:
            response, code = error.render(id), error.code
        except Refused as no:
            active, code = no.operation_id, no.code
            said = SAID.get(no.code, no.code)
            response = ApiError(no.code, said, bool(active), active).render(id)
        except Exception:
            logging.exception(id)
            code = Http.INTERNAL
            response = ApiError(code, "a bug; see the log").render(id)
        note(request, response.status_code, code)
        if then := getattr(request.state, "noted", None):
            then()
        response.headers["X-Request-Id"] = id
        if unended(request):
            response.headers["Connection"] = "close"
        if response.status_code == 401 and request.url.path == MCP:
            response.headers["WWW-Authenticate"] = challenge(request)
        return response

    app.add_middleware(Lapsing, store=store)
    app.add_middleware(Durable, store=store)
    app.add_middleware(Release)
    app.add_middleware(Logged)
    return app
