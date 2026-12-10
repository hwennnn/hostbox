import asyncio
import logging
import re
from typing import Annotated, Literal

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field

from hostbox.api import wire
from hostbox.api.auth import CALLER, RULES, SESSION_KEY, WIDE, linked, refuse_to_act
from hostbox.api.errors import ApiError
from hostbox.api.files import running, seated
from hostbox.api.pair import digest
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.engine.reasons import guest_said
from hostbox.runtime.base import (
    END_INPUT,
    INPUT,
    SCREEN_SECONDS,
    SHELL,
    ExecSpec,
    RuntimeUnavailable,
)

SECONDS = 30
OUTPUT_CAP = 64 * 2**20
STDERR_MOST = 8 * 2**10  # read for the log line, which shows its first 512 characters
PNG = b"\x89PNG\r\n\x1a\n"
LOST = "the runtime stopped answering; call again to see the desktop as it is"
TAKEN = "display :0 or a desktop folder is another user's; stop and start the machine"
OFF = "the desktop is not running; start it first"
UNSURE = ("the agent's input may still be running in the machine, so it stays blind "
          "and yours waits: take over again, or hand back")
DISPLAY = {"DISPLAY": ":0", "XAUTHORITY": "/data/desktop/Xauthority"}
BUTTONS = {"left": "1", "middle": "2", "right": "3"}
WHEEL = {"up": "4", "down": "5", "left": "6", "right": "7"}
RULES.update(dict.fromkeys((
    "POST /v1/machines/{id}/desktop", "GET /v1/machines/{id}/desktop/screenshot",
    "POST /v1/machines/{id}/desktop/actions",
), WIDE))


class Action(wire.Body):
    type: Literal["click", "move", "drag", "scroll", "type", "key", "open"]
    x: int | None = Field(None, ge=0, le=3839)
    y: int | None = Field(None, ge=0, le=2159)
    button: Literal["left", "middle", "right"] = "left"
    double: bool = False
    direction: Literal["up", "down", "left", "right"] | None = None
    amount: int = Field(1, ge=1, le=50)
    text: str | None = Field(None, min_length=1, max_length=2000)
    keys: list[Annotated[str, Field(pattern=r"^[A-Za-z0-9_]{1,32}$")]] | None = Field(
        None, min_length=1, max_length=8)
    path: list[list[int]] | None = None
    url: str | None = None


def xdotool(body: Action) -> list[str]:
    """The agent's action as xdotool's arguments, run with no shell."""
    for name in {"click": "xy", "move": "xy", "scroll": ["direction"], "type": ["text"],
                 "key": ["keys"]}.get(body.type, ()):  # fmt: skip
        if getattr(body, name) is None:
            raise ApiError(Http.BAD_REQUEST, f"{name}: a {body.type} action needs it")
    at = ["mousemove", str(body.x), str(body.y)]
    match body.type:
        case "move":
            return ["xdotool", *at]
        case "click":
            times = "2" if body.double else "1"
            return ["xdotool", *at, "click", "--repeat", times, BUTTONS[body.button]]
        case "scroll":
            wheel = WHEEL[body.direction]
            return ["xdotool", "click", "--repeat", str(body.amount), wheel]
        case "type":
            return ["xdotool", "type", "--delay", "12", "--", body.text]
        case "key":
            return ["xdotool", "key", "--", "+".join(body.keys)]
    said = f"type: {body.type} is not served yet; use click, move, scroll, type, or key"
    raise ApiError(Http.FEATURE_DISABLED, said)


def held(control) -> ApiError:
    since, asked = wire.stamp(control.since), control.asked
    why = f" after your request_human ({asked['reason']})" if asked else ""
    said = (f"a person took the controls{why} at {since}; the screen is theirs until "
            "they hand back or close their viewer for 30 seconds")  # fmt: skip
    return ApiError(Http.CONTROL_HELD, said, True, retry_after=5,
                    controller=control.controller, since=since)  # fmt: skip


def hidden(state, machine: t.Machine, session: str):
    """The control a watch link's session may not see past: another person's. The
    agent is blind then too, so a link its agent opened shows it nothing more."""
    control = state.controls.get(machine.id)
    if linked(session) and control and control.instance_id == machine.instance_id:
        if control.settle(state.controls.clock()).holder not in (None, session):
            return control
    return None


def unheld(state, machine: t.Machine) -> tuple:
    """The agent's admission: its control and the epoch it was admitted in, taken
    before any wait, so a takeover during one refuses the call."""
    control = state.controls.of(machine.id, machine.instance_id)
    if control.controller != "agent":
        raise held(control)
    return control, control.epoch


async def script(state, machine, *args: str, admitted=None,
                 stdin: bytes | None = None) -> tuple[int | None, bytes]:  # fmt: skip
    """The template's hostbox-desktop, run as desktop. No API caller can ask the
    runtime for that user, so these few commands are the only way to the screen."""
    argv = args if args[0] == "xdotool" else ("hostbox-desktop", *args)
    env = DISPLAY if args[0] == "xdotool" else {}
    seconds = SCREEN_SECONDS if args == ("stop",) else SECONDS
    spec = ExecSpec([*argv], "/", env, stdin, "desktop", seconds)
    control, epoch = admitted or (None, None)
    if control:  # A takeover handed back early still ends input: none starts under it.
        await control.ended.wait()
    out, err = bytearray(), bytearray()
    control and control.idle.clear()
    try:
        refuse_to_act(state.store)
        if control and control.epoch != epoch:
            raise held(control)
        handle = await state.runtime.exec(machine.instance_id, spec)
        if control:
            control.acting = handle
            if control.epoch != epoch:
                await handle.kill()
        async for stream, data in handle.output():
            err += data[: STDERR_MOST + 1 - len(err)] if stream == "stderr" else b""
            out += data[: OUTPUT_CAP - len(out)] if stream == "stdout" else b""
        status = await handle.wait()
        if status.timed_out:
            logging.warning("%s %s ran past its %d s", *argv[:2], seconds)
    except RuntimeUnavailable as error:
        logging.warning("desktop: %s", error.reason)
        raise ApiError(Http.HOST_UNAVAILABLE, LOST, True) from error
    finally:
        if control:
            control.acting = None
            control.idle.set()
        err and logging.warning("%s %s: %s", *argv[:2], _guest(state, bytes(err)))
    if control and control.epoch != epoch:
        raise held(control)
    return status.exit_code, bytes(out)


def _guest(state, err: bytes) -> str:
    live = state.pairing.live
    with state.store.read() as tx:
        values = [s.value for s in tx.secrets()]

    def is_code(typed):
        return live is not None and digest(typed) == live.digest

    return guest_said(err, values, is_code, read=STDERR_MOST)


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
    if body.action == "request_human" and body.reason is None:
        raise ApiError(Http.BAD_REQUEST, "reason: say what the person should do")
    person = request.scope.get(SESSION_KEY, "owner") if CALLER.get() is None else None
    if body.action in ("takeover", "handback") and person is None:
        said = f"{body.action} is a person's, from the dashboard's viewer, not a token"
        raise ApiError(Http.PERMISSION_DENIED, said)
    if linked(person) and body.action not in ("status", "takeover", "handback"):
        said = f"a watch link watches, takes control, and hands back; not {body.action}"
        raise ApiError(Http.PERMISSION_DENIED, said)
    machine = with_desktop(state, id)
    if body.action not in ("status", "start", "stop"):
        async with seated(state, machine):
            if (size := await screen(state, machine)) is None:
                raise ApiError(Http.DESKTOP_NOT_RUNNING, OFF)
            control = state.controls.of(machine.id, machine.instance_id)
            if body.action == "takeover" and hidden(state, machine, person):
                raise held(control)
            await changed(state, control, body, person, machine)
            return JSONResponse(shown(control, size, person))
    async with seated(state, machine), state.controls.lock(machine.id):
        size = None if body.action == "stop" else await screen(state, machine)
        if body.action == "start":  # on a running screen, starts an ended browser
            code, _ = await script(state, machine, str(body.width), str(body.height))
            if code != 0 and (size is None or code != 3):  # 3: a script before that
                raise did_not("start", code)
            if size is None and (size := await screen(state, machine)) is None:
                raise did_not("start", code)
        if body.action == "stop":
            size, (code, _) = None, await script(state, machine, "stop")
            if code != 0:
                raise did_not("stop", code)
        if size is None:
            state.controls.pop(machine.id, None)
            return JSONResponse(shown(None, (None, None)))
        control = state.controls.of(machine.id, machine.instance_id)
        return JSONResponse(shown(control, size, person))


async def ended(state, machine) -> bool:
    """Ends every agent input still running in the guest, one no call of this
    process knows of included, and says whether the guest confirms none is left."""
    spec = ExecSpec([*SHELL, END_INPUT, INPUT], "/", DISPLAY, None, "desktop", 10)
    try:
        status = await (await state.runtime.exec(machine.instance_id, spec)).wait()
    except RuntimeUnavailable as error:
        logging.warning("desktop: %s", error.reason)
        return False
    return status.exit_code == 0 and not status.timed_out


async def changed(state, control, body: wire.Desktop, person, machine) -> None:
    """A takeover ends the agent's input in the guest before the person's passes."""
    now = state.controls.clock()
    if body.action == "takeover":
        epoch = control.take(person, now)
        control.ending += 1
        control.ended.clear()
        try:
            if control.acting:
                await control.acting.kill()
            await asyncio.wait_for(control.idle.wait(), SECONDS)
            if not await ended(state, machine):
                raise ApiError(Http.HOST_UNAVAILABLE, UNSURE, True)
        except (TimeoutError, RuntimeUnavailable):
            raise ApiError(Http.HOST_UNAVAILABLE, UNSURE, True) from None
        finally:
            control.ending -= 1
            if not control.ending:
                control.ended.set()
        control.ready(epoch)
    elif body.action == "handback":
        control.give(person, now)
    else:
        asked = body.action == "request_human"
        control.asked = asked and {"reason": body.reason, "at": wire.stamp(now)} or None


def shown(control, size: tuple, person: str | None = None) -> dict[str, object]:
    return {
        "running": control is not None, "width": size[0], "height": size[1],
        "controller": control.controller if control else "agent",
        "controllerSince": wire.stamp(control and control.since),
        "yours": bool(control and person and control.holder == person),
        "viewers": sum(control.viewers.values()) if control else 0,
        "humanRequested": control.asked if control else None,
    }  # fmt: skip


async def screenshot(request: Request, id: str) -> Response:
    state = request.app.state
    machine = with_desktop(state, id)
    async with seated(state, machine), state.controls.lock(machine.id):
        admitted = unheld(state, machine)
        code, png = await script(state, machine, "screenshot", admitted=admitted)
        if code == 0 and png.startswith(PNG):
            return Response(png, media_type="image/png")
        if await screen(state, machine) is None:
            raise ApiError(Http.DESKTOP_NOT_RUNNING, OFF)
    raise did_not("screenshot", code)


async def desktop_action(request: Request, id: str) -> Response:
    """One agent input action, one at a time per desktop, refused while a person
    holds control."""
    state = request.app.state
    argv = xdotool(Action.parse(await request.body()))
    machine = with_desktop(state, id)
    async with seated(state, machine), state.controls.lock(machine.id):
        code, _ = await script(state, machine, *argv, admitted=unheld(state, machine))
        if code != 0 and await screen(state, machine) is None:
            raise ApiError(Http.DESKTOP_NOT_RUNNING, OFF)
    if code != 0:
        raise did_not(argv[1], code)
    return JSONResponse({"ok": True})
