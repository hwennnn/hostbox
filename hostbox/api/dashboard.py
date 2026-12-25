"""Serve dashboard pages and open browser sessions."""

from datetime import UTC, datetime
from hmac import compare_digest
from importlib.metadata import version

from fastapi import Request, Response
from fastapi.responses import HTMLResponse

from hostbox.api import wire
from hostbox.api.auth import LINK_SECONDS, SESSION_SECONDS, make_session
from hostbox.api.errors import ApiError
from hostbox.api.tokens import listed
from hostbox.api.viewing import redeem
from hostbox.api.watch import pool
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.idle import Signals, quiet_since, run_ends_at
from hostbox.domain.types import MachineState as S
from hostbox.web import page

KEPT_IN = {"Content-Security-Policy": page.POLICY, "Cache-Control": "no-store"}


async def open_session(request: Request) -> Response:
    body, state = wire.Session.parse(await request.body()), request.app.state
    now, name, age, value = datetime.now(UTC), state.cookie, SESSION_SECONDS, None
    if body.token is not None:
        if not compare_digest(body.token.encode(), state.token.encode()):
            raise ApiError(Http.INVALID_KEY, "only the owner token opens the dashboard")
    elif body.code is None:
        said = "send the code hostbox pair printed, or the owner token"
        raise ApiError(Http.BAD_REQUEST, said)
    elif value := redeem(state, body.code, now):
        name, age = state.link, LINK_SECONDS
    elif not state.pairing.redeem(body.code, now):
        said = "this code does not work; run hostbox pair for a new one"
        raise ApiError(Http.INVALID_TICKET, said)
    answer = Response(status_code=204)
    answer.set_cookie(
        name, value or make_session(state.token, now), max_age=age,
        httponly=True, samesite="strict",
        secure=request.headers.get("host", "").lower() not in state.loopback,
    )  # fmt: skip
    return answer


def at_work(state, tx, m, ends, now) -> dict[str, object]:
    """The machine object, with what its row shows beside it."""
    active, ran = tx.active_operation(m.id), tx.execs(m.id, limit=1)
    signals = Signals(
        active=active is not None, lease_ends=ends.get(m.id),
        draining=state.converger.draining,
    )  # fmt: skip
    maker = m.token_id and tx.token_by_ref(m.token_id)
    running = m.state is S.RUNNING
    quiet = running and not active and quiet_since(m, signals)
    kept = [
        s for s in state.sampler.samples.get(m.id, ()) if s.run == m.run_started_at
    ][-2:] if running else []  # fmt: skip
    control = state.controls.get(m.id)
    asks = control and control.instance_id == m.instance_id and control.asked
    cpu = None
    if len(kept) == 2:
        spent = kept[1].stats.cpu_seconds - kept[0].stats.cpu_seconds
        seconds = (kept[1].at - kept[0].at).total_seconds()
        # A counter that went down was reset: no rate until the next sample.
        cpu = round(100 * spent / seconds) if spent >= 0 else None
    return wire.machine(state, tx, m) | {
        "queued": active and tx.queue_position(active.id),
        "exec": ran and (ran[0].command, ran[0].exit_code),
        "memMiB": kept[-1].stats.mem_bytes // 2**20 if kept else None, "cpu": cpu,
        "idleSince": quiet if quiet and quiet <= now else None,
        "stopsAt": run_ends_at(m, now, signals), "by": maker.name if maker else "owner",
        "asks": asks or None,
    }  # fmt: skip


async def dashboard(request: Request) -> Response:
    state, now = request.app.state, datetime.now(UTC)
    host = wire.host(state)
    if "mcp" not in host and not state.host.allowed_hosts:
        host["mcp"] = {"url": f"http://{state.loopback[0]}/mcp", "reach": "local"}
    if not request.state.signed_in:
        return HTMLResponse(page.signin(host["hostname"]), headers=KEPT_IN)
    with state.store.read() as tx:
        tokens = listed(tx, now)
        listing = tx.live_machines()
        ends = tx.lease_ends()
        machines = [at_work(state, tx, m, ends, now) for m in listing]
    shown = page.pool(host, pool(state), tokens, machines, version("hostbox"), now)
    return HTMLResponse(shown, headers=KEPT_IN)


async def machine_page(request: Request, id: str) -> Response:
    state, now = request.app.state, datetime.now(UTC)
    host = wire.host(state)
    if not request.state.signed_in:
        return HTMLResponse(page.signin(host["hostname"]), headers=KEPT_IN)
    with state.store.read() as tx:
        machine = tx.machine_by_ref(id)
        if machine is None:
            raise ApiError(Http.NOT_FOUND, f"no machine {id!r}")
        shown = at_work(state, tx, machine, tx.lease_ends(), now)
    headers = {**KEPT_IN, "Content-Security-Policy": page.FRAMING}
    drawn = page.machine_page(host, pool(state), version("hostbox"), shown, now)
    return HTMLResponse(drawn, headers=headers)


async def screen_page(request: Request, id: str) -> Response:
    """The viewer. Its policy lets its script reach this origin and this
    machine's screen, and run nothing but hostboxd's own scripts."""
    state = request.app.state
    if not request.state.signed_in:
        return HTMLResponse(page.signin(wire.host(state)["hostname"]), headers=KEPT_IN)
    with state.store.read() as tx:
        machine = tx.machine_by_ref(id)
    if machine is None:
        raise ApiError(Http.NOT_FOUND, f"no machine {id!r}")
    host = request.headers["host"].lower()
    scheme = "ws" if host in state.loopback else "wss"
    allowed = page.watching(f"{scheme}://{host}/v1/machines/{machine.id}/vnc")
    framed = request.query_params.get("framed") == "1"
    shown = page.screen(machine.name, machine.id, framed)
    return HTMLResponse(shown, headers={**KEPT_IN, "Content-Security-Policy": allowed})


async def script(request: Request, name: str) -> Response:
    if name not in page.SCRIPTS:
        raise ApiError(Http.NOT_FOUND, f"hostboxd serves no script {name!r}")
    policy = {"Content-Security-Policy": page.watching()}
    headers = KEPT_IN | policy | {"X-Content-Type-Options": "nosniff"}
    return Response(page.SCRIPTS[name], media_type="text/javascript", headers=headers)
