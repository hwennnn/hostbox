import asyncio
import secrets
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import Request, WebSocket
from fastapi.responses import JSONResponse
from pydantic import Field

from hostbox.api import wire
from hostbox.api.auth import check_host, refuse_a_browser
from hostbox.api.errors import ApiError
from hostbox.api.files import running
from hostbox.api.lookup import ulid
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime.base import RuntimeUnavailable, TcpPort

PORT = "/v1/machines/{id}/ports/{port}"
PROTOCOL, TICKET = "hostbox-port.v1", "hostbox-ticket."
UNUSABLE = "this ticket is unknown, used, expired, or for another machine or port"


class Access(wire.Body):
    purpose: Literal["port"]
    port: int = Field(ge=1, le=65535)


async def ask_access(request: Request, id: str) -> JSONResponse:
    body = Access.parse(await request.body())
    machine, tickets = running(request.app.state, id), request.app.state.tickets
    now = datetime.now(UTC)
    for gone in [k for k, (*_, ends) in tickets.items() if ends <= now]:
        del tickets[gone]
    ticket, ends = secrets.token_urlsafe(32), now + timedelta(seconds=60)
    tickets[ticket] = (machine.id, body.port, ends)
    url = f"/v1/machines/{machine.id}/ports/{body.port}"
    return JSONResponse({"ticket": ticket, "expiresAt": wire.stamp(ends), "url": url})


async def opened(websocket: WebSocket, id: str, port: int):
    state = websocket.app.state
    check_host(websocket)
    refuse_a_browser(websocket)
    offered = websocket.scope.get("subprotocols", [])
    tickets = [x.removeprefix(TICKET) for x in offered if x.startswith(TICKET)]
    if PROTOCOL not in offered or len(tickets) != 1:
        said = f"offer the subprotocols {PROTOCOL} and {TICKET}<ticket>"
        raise ApiError(Http.BAD_REQUEST, said)
    with state.store.transaction() as tx:
        machine = tx.machine_by_ref(id)
    held = state.tickets.pop(tickets[0], None)
    live = held and held[2] > datetime.now(UTC)
    if not live or held[:2] != (machine and machine.id, port):
        raise ApiError(Http.INVALID_TICKET, UNUSABLE)
    if machine.state is not t.MachineState.RUNNING:
        raise ApiError(Http.MACHINE_NOT_RUNNING, f"machine is {machine.state}")
    try:
        return await state.runtime.open_stream(machine.instance_id, TcpPort(port))
    except RuntimeUnavailable as error:
        raise ApiError(Http.HOST_UNAVAILABLE, error.reason) from error


async def port_stream(websocket: WebSocket, id: str, port: int) -> None:
    try:
        reader, writer = await opened(websocket, id, port)
    except ApiError as error:
        return await websocket.send_denial_response(error.render(f"req_{ulid()}"))

    async def inward() -> None:
        while (message := await websocket.receive())["type"] != "websocket.disconnect":
            writer.write(message.get("bytes") or b"")
            await writer.drain()

    async def outward() -> None:
        while data := await reader.read(2**16):
            await websocket.send_bytes(data)

    await websocket.accept(PROTOCOL)
    pumps = [asyncio.create_task(pump) for pump in (inward(), outward())]
    try:
        await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for pump in pumps:
            pump.cancel()
        await asyncio.gather(*pumps, return_exceptions=True)
        writer.close()
        with suppress(RuntimeError, OSError):
            await websocket.close()
