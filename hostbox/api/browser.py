"""The agent's browser by page reference, through the guest's broker as desktop."""

import json
import re
from typing import Literal

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from pydantic import Field

from hostbox.api import wire
from hostbox.api.auth import RULES, WIDE
from hostbox.api.desktop import OFF, did_not, screen, script, unheld, with_desktop
from hostbox.api.errors import ApiError
from hostbox.api.files import seated
from hostbox.domain.errors import HttpErrorCode as Http

SNAPSHOT_MOST = 320 * 2**10  # the broker cuts its text at 256 KiB, and 20 tabs
USAGE, UNSERVED, STALE, COVERED, REFUSED = 2, 3, 4, 5, 6
KEYS = ("Enter", "Tab", "Escape", "Backspace", "Delete", "ArrowLeft", "ArrowUp",
        "ArrowRight", "ArrowDown", "Home", "End", "PageUp", "PageDown", "Space")
NEEDS = {"click": {"ref"}, "type": {"ref", "text"}, "press": {"key"},
         "navigate": {"url"}, "tab": {"tab", "action"}}  # fmt: skip
URL = re.compile(r"(?=.{1,2048}\Z)((?i:https?)://(\[[0-9A-Fa-f:.]+\]|[^\x00-\x20\x7f/?#@:\[\]]+)(:[0-9]{1,5})?"
                 r"([/?#][^\x00-\x20\x7f]*)?|about:blank)")  # as the broker checks it
PAGE = {"url": str, "title": str, "snapshot": str, "tabs": list}
TAB = {"id": str, "url": str, "title": str, "current": bool}
WENT = {"url": str, "title": str, "loading": bool}
TABS = {"tabs": list}
OLD = ("this machine's template serves no browser commands: build desktop again with "
       "hostbox template build desktop, and make the machine from it")
UNREAD = "cannot read the browser's answer; check hostboxd's log, or stop the desktop"
RULES.update(dict.fromkeys((
    "GET /v1/machines/{id}/browser/snapshot", "POST /v1/machines/{id}/browser/actions",
), WIDE))


class BrowserAction(wire.Body):
    type: Literal["click", "type", "press", "navigate", "tab"]
    ref: str | None = Field(None, pattern=r"^e[0-9]{1,6}$")
    text: str | None = Field(None, min_length=1, max_length=2000)
    key: Literal[KEYS] | None = None
    url: str | None = None
    tab: str | None = Field(None, pattern=r"^t[0-9]{1,6}$")
    action: Literal["select", "close"] | None = None

    def args(self) -> tuple[str, ...]:
        fields = ("ref", "text", "key", "url", "tab", "action")
        given = {name for name in fields if getattr(self, name) is not None}
        if wrong := sorted(given ^ NEEDS[self.type]):
            how = "needs" if wrong[0] in NEEDS[self.type] else "takes no"
            said = f"{wrong[0]}: a {self.type} action {how} it"
            raise ApiError(Http.BAD_REQUEST, said)
        if self.url is not None and not URL.fullmatch(self.url):
            said = "url: an http or https address of at most 2048 characters"
            raise ApiError(Http.BAD_REQUEST, said)
        named = self.key or self.ref or self.tab
        return (self.type, *filter(None, (self.action, named)))


async def broker(state, machine, *args: str, stdin: bytes | None = None) -> bytes:
    """One request to the guest's broker, refused while a person holds control."""
    async with seated(state, machine), state.controls.lock(machine.id):
        admitted = unheld(state, machine)
        if await screen(state, machine) is None:
            raise ApiError(Http.DESKTOP_NOT_RUNNING, OFF)
        code, out = await script(state, machine, "browser", *args, admitted=admitted,
                                 stdin=stdin)  # fmt: skip
    if code in (USAGE, UNSERVED):  # a broker from before the command
        raise ApiError(Http.OPERATION_CONFLICT, OLD, False)
    if code == STALE:
        what = "no open tab" if args[0] == "tab" else "nothing on the page"
        said = f"{args[-1]} names {what} now; take a snapshot again"
        raise ApiError(Http.OPERATION_CONFLICT, said, False)
    if code == COVERED:
        said = (f"something else covers {args[-1]} where it would be clicked: scroll, "
                "or close what covers it, and take a snapshot again")
        raise ApiError(Http.OPERATION_CONFLICT, said, False)
    if code == REFUSED:
        raise ApiError(Http.BAD_REQUEST, "Chromium would not open that address", False)
    if code != 0:
        raise did_not(f"browser {args[0]}", code)
    return out


def shaped(said, shape: dict[str, type]) -> bool:
    return isinstance(said, dict) and said.keys() == shape.keys() and all(
        type(said[name]) is kind for name, kind in shape.items())


def page(out: bytes, shape: dict[str, type]) -> dict:
    """The guest's answer is a page's content: shaped as the spec says, or none."""
    try:
        said = json.loads(out) if len(out) <= SNAPSHOT_MOST else None
        json.dumps(said, ensure_ascii=False).encode()  # a lone surrogate cannot pass on
    except ValueError:
        said = None
    tabs = shaped(said, shape) and said.get("tabs", [])
    if tabs is False or not all(shaped(tab, TAB) and re.fullmatch(
            r"t[0-9]{1,6}", tab["id"]) for tab in tabs):  # fmt: skip
        raise ApiError(Http.HOST_UNAVAILABLE, UNREAD, False)
    return said


async def browser_snapshot(request: Request, id: str) -> Response:
    state = request.app.state
    machine = with_desktop(state, id)
    return JSONResponse(page(await broker(state, machine, "snapshot"), PAGE))


async def browser_action(request: Request, id: str) -> Response:
    state = request.app.state
    body = BrowserAction.parse(await request.body())
    args, given = body.args(), (body.text or body.url or "").encode() or None
    machine = with_desktop(state, id)
    out = await broker(state, machine, *args, stdin=given)
    shape = {"navigate": WENT, "tab": TABS}.get(body.type)
    return JSONResponse(page(out, shape) if shape else {"ok": True})
