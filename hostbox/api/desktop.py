import logging
import re
from datetime import UTC, datetime

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.auth import RULES, WIDE, refuse_to_act
from hostbox.api.errors import ApiError
from hostbox.api.files import running, seated
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.runtime.base import ExecSpec, RuntimeUnavailable

SECONDS = 30
OUTPUT_CAP = 64 * 2**20
PNG = b"\x89PNG\r\n\x1a\n"
LOST = "the runtime stopped answering; call again to see the desktop as it is"
TAKEN = "display :0 or a desktop folder is another user's; stop and start the machine"
RULES.update(dict.fromkeys((
    "POST /v1/machines/{id}/desktop", "GET /v1/machines/{id}/desktop/screenshot",
), WIDE))


async def script(state, machine: t.Machine, *args: str) -> tuple[int | None, bytes]:
    """The template's hostbox-desktop, run as desktop. No API caller can ask the
    runtime for that user, so these few commands are the only way to the screen."""
    spec = ExecSpec(["hostbox-desktop", *args], "/", {}, None, "desktop", SECONDS)
    out = bytearray()
    try:
        refuse_to_act(state.store)
        handle = await state.runtime.exec(machine.instance_id, spec)
        async for stream, data in handle.output():
            if stream == "stderr":
                logging.warning("hostbox-desktop %s: %r", args[0], data[:512])
            out += data[: OUTPUT_CAP - len(out)] if stream == "stdout" else b""
        status = await handle.wait()
    except RuntimeUnavailable as error:
        logging.warning("desktop: %s", error.reason)
        raise ApiError(Http.HOST_UNAVAILABLE, LOST, True) from error
    return status.exit_code, bytes(out)


async def screen(state, machine: t.Machine) -> tuple[int | None, ...] | None:
    """The size of the screen the guest runs now, or None when it runs none."""
    code, out = await script(state, machine, "status")
    if code == 1:
        return None
    found = re.fullmatch(rb"(\d{1,5}) (\d{1,5})\n?", out)
    if code != 0 or not found:
        said = "cannot read the screen; check hostboxd's log, or stop the desktop"
        raise ApiError(Http.HOST_UNAVAILABLE, said)
    return tuple(map(int, found.groups()))


def did_not(what: str, code: int | None) -> ApiError:
    said = TAKEN if code == 3 else f"hostbox-desktop {what} ended with {code}"
    return ApiError(Http.OPERATION_CONFLICT, f"{said}; hostboxd's log has more")


def with_desktop(state, id: str) -> t.Machine:
    machine = running(state, id)
    if wire.has_desktop(state, machine):
        return machine
    said = f"{machine.name} has no desktop: make one from a template with desktop true"
    raise ApiError(Http.UNSUPPORTED_ON_RUNTIME, said, capability="desktop")


async def desktop(request: Request, id: str) -> Response:
    body, state = wire.Desktop.parse(await request.body()), request.app.state
    if body.action not in ("status", "start", "stop"):
        said = f"action: {body.action} is not served yet; use status, start, or stop"
        raise ApiError(Http.FEATURE_DISABLED, said)
    machine = with_desktop(state, id)
    async with seated(state, machine), state.controls.lock(machine.id):
        size = None if body.action == "stop" else await screen(state, machine)
        if body.action == "start" and size is None:
            code, _ = await script(state, machine, str(body.width), str(body.height))
            if code != 0:
                raise did_not("start", code)
            if (size := await screen(state, machine)) is None:
                raise did_not("start", code)
        if body.action == "stop":
            size, (code, _) = None, await script(state, machine, "stop")
            if code != 0:
                raise did_not("stop", code)
        if size is None:
            state.controls.pop(machine.id, None)
            return JSONResponse(shown(None, (None, None)))
        control = state.controls.of(machine.id, machine.instance_id, datetime.now(UTC))
        return JSONResponse(shown(control, size))


def shown(control, size: tuple) -> dict[str, object]:
    return {
        "running": control is not None, "width": size[0], "height": size[1],
        "controller": control.controller if control else "agent",
        "controllerSince": wire.stamp(control and control.since), "yours": False,
        "viewers": 0, "humanRequested": None,
    }  # fmt: skip


async def screenshot(request: Request, id: str) -> Response:
    state = request.app.state
    machine = with_desktop(state, id)
    held = state.controls.get(machine.id)
    if held and held.controller != "agent" and held.instance_id == machine.instance_id:
        said = f"a person holds the controls since {wire.stamp(held.since)}"
        raise ApiError(Http.CONTROL_HELD, said, True, retry_after=5,
                       controller=held.controller, since=wire.stamp(held.since))
    async with seated(state, machine), state.controls.lock(machine.id):
        code, png = await script(state, machine, "screenshot")
        if code == 0 and png.startswith(PNG):
            return Response(png, media_type="image/png")
        if await screen(state, machine) is None:
            raise ApiError(Http.DESKTOP_NOT_RUNNING, "the desktop is not running")
    raise did_not("screenshot", code)
