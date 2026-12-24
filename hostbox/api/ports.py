"""Authorize and relay connections to guest ports and desktop displays."""

import asyncio
import logging
import secrets
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from pydantic import Field

from hostbox.api import auth, wire
from hostbox.api.auth import CALLER, SESSION_KEY, check_host, linked, refuse_a_browser
from hostbox.api.desktop import held as taken
from hostbox.api.desktop import hidden, screen, with_desktop
from hostbox.api.errors import ApiError
from hostbox.api.files import running, touch
from hostbox.api.lookup import ulid
from hostbox.desktop.rfb import Inbound, Refused
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime.base import VNC, RuntimeUnavailable, TcpPort

PORT, SCREEN = "/v1/machines/{id}/ports/{port}", "/v1/machines/{id}/vnc"
PROTOCOL, VIEWER, TICKET = "hostbox-port.v1", "hostbox-vnc.v1", "hostbox-ticket."
UNUSABLE = "this ticket is unknown, used, expired, or for another machine or port"
WATCHED_SECONDS = 30


class Access(wire.Body):
    purpose: Literal["port", "vnc"]
    port: int | None = Field(None, ge=1, le=65535)
    viewOnly: bool | None = None


async def ask_access(request: Request, id: str) -> JSONResponse:
    body, state = Access.parse(await request.body()), request.app.state
    vnc = body.purpose == "vnc"
    if not vnc and body.port is None:
        raise ApiError(Http.BAD_REQUEST, "port: purpose port needs a port")
    if (extra := "port" if vnc else "viewOnly") in body.model_fields_set:
        said = f"unknown field {extra!r} for purpose {body.purpose}"
        raise ApiError(Http.UNKNOWN_FIELD, said)
    session = request.scope.get(SESSION_KEY, "owner")
    if linked(session) and not vnc:
        said = "a watch link opens a screen, not a port"
        raise ApiError(Http.PERMISSION_DENIED, said)
    machine = with_desktop(state, id) if vnc else running(state, id)
    if vnc and (other := hidden(state, machine, session)):
        raise taken(other)
    now, tickets = datetime.now(UTC), state.tickets
    for gone in [k for k, (_, _, ends, *_) in tickets.items() if ends <= now]:
        del tickets[gone]
    ticket, ends = secrets.token_urlsafe(32), now + timedelta(seconds=60)
    held = machine.id, body.port or "vnc", ends, body.viewOnly is not False, session
    tickets[ticket] = held
    url = f"/v1/machines/{machine.id}/{'vnc' if vnc else f'ports/{body.port}'}"
    return JSONResponse({"ticket": ticket, "expiresAt": wire.stamp(ends), "url": url})


async def opened(websocket: WebSocket, id: str, target, protocol: str):
    state = websocket.app.state
    check_host(websocket)
    refuse_a_browser(websocket)
    offered = websocket.scope.get("subprotocols", [])
    tickets = [x.removeprefix(TICKET) for x in offered if x.startswith(TICKET)]
    if protocol not in offered or len(tickets) != 1:
        said = f"offer the subprotocols {protocol} and {TICKET}<ticket>"
        raise ApiError(Http.BAD_REQUEST, said)
    with state.store.read() as tx:
        machine = tx.machine_by_ref(id)
    held = state.tickets.pop(tickets[0], None)
    live = held and held[2] > datetime.now(UTC)
    if not live or held[:2] != (machine and machine.id, target):
        raise ApiError(Http.INVALID_TICKET, UNUSABLE)
    if linked(held[-1]) and not auth.link_live(state, held[-1], datetime.now(UTC)):
        raise ApiError(Http.INVALID_KEY, "this watch link has ended; ask for a new one")
    if machine.state is not t.MachineState.RUNNING:
        raise ApiError(Http.MACHINE_NOT_RUNNING, f"machine is {machine.state}")
    if target == "vnc" and await screen(state, machine) is None:
        raise ApiError(Http.DESKTOP_NOT_RUNNING, "the desktop is not running")
    far = VNC if target == "vnc" else TcpPort(target)
    try:
        return machine, held, *await state.runtime.open_stream(machine.instance_id, far)
    except RuntimeUnavailable as error:
        raise ApiError(Http.HOST_UNAVAILABLE, error.reason) from error


def screened(state, machine: t.Machine, held: tuple):
    """A viewer's bytes with its input dropped unless the ticket was for control
    and its session holds control now, asked as each message completes."""
    inbound, (*_, view_only, session) = Inbound(), held

    def kept(data: bytes) -> bytes:
        control = state.controls.get(machine.id)
        acts = not view_only and control is not None and (
            control.instance_id == machine.instance_id
            and control.may_act(session, state.controls.clock())
        )
        try:
            return inbound.feed(data, acts)
        except Refused as error:
            logging.warning("vnc %s: %s", machine.id, error)
            raise

    return kept


async def vnc_stream(websocket: WebSocket, id: str) -> None:
    CALLER.set(None)  # Only the owner and a watch link get a ticket.
    await relay(websocket, id, "vnc", VIEWER)


async def port_stream(websocket: WebSocket, id: str, port: int) -> None:
    await relay(websocket, id, port, PROTOCOL)


async def relay(websocket: WebSocket, id: str, target, protocol: str) -> None:
    state = websocket.app.state
    try:
        machine, held, reader, writer = await opened(websocket, id, target, protocol)
    except ApiError as error:
        response = error.render(id := f"req_{ulid()}")
        response.headers["X-Request-Id"] = id
        return await websocket.send_denial_response(response)
    kept = screened(state, machine, held) if target == "vnc" else bytes

    async def inward() -> None:
        while (message := await websocket.receive())["type"] != "websocket.disconnect":
            writer.write(kept(message.get("bytes") or b""))
            await writer.drain()

    async def watched() -> None:
        try:
            while True:
                touch(state, machine)
                await asyncio.sleep(WATCHED_SECONDS)
        finally:
            touch(state, machine)

    async def outward() -> None:
        while data := await reader.read(2**16):
            if target == "vnc" and hidden(state, machine, held[-1]):
                break
            await websocket.send_bytes(data)

    await websocket.accept(protocol)
    more = (watched(),) if target == "vnc" else ()
    more += (auth.link_ended(state, held[-1]),) if linked(held[-1]) else ()
    pumps = [asyncio.create_task(p) for p in (inward(), outward(), *more)]
    seen = target == "vnc" and state.controls.of(machine.id, machine.instance_id)
    seen and seen.opened(held[-1])
    try:
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        seen and seen.closed(held[-1], state.controls.clock())
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        writer.close()
        # A viewer that closed or was cut off first: there is nothing left to close.
        with suppress(RuntimeError, OSError, WebSocketDisconnect):
            await websocket.close()
