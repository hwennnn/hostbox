"""Exchange one-use desktop links for browser access."""

import secrets
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from fastapi import Request
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.auth import CALLER, RULES, WIDE, make_link
from hostbox.api.desktop import with_desktop

LIFETIME = timedelta(seconds=300)
LIVE = 1000
RULES["POST /v1/machines/{id}/desktop/view"] = WIDE


def digest(code: str) -> bytes:
    return sha256(code.encode(errors="replace")).digest()


async def mint(request: Request, id: str) -> JSONResponse:
    """A one-use code, in a link's fragment, that signs a browser in to this
    machine's viewer alone, for as long as the token that asked for it lives."""
    state, now = request.app.state, datetime.now(UTC)
    machine, token = with_desktop(state, id), CALLER.get()
    links = state.links
    for gone in [k for k, (*_, ends) in links.items() if ends <= now]:
        del links[gone]
    while len(links) >= LIVE:
        del links[next(iter(links))]
    code, ends = secrets.token_urlsafe(32), now + LIFETIME
    links[digest(code)] = machine.id, token.id if token else "owner", ends
    host = request.headers["host"].lower()
    scheme = "http" if host in state.loopback else "https"
    url = f"{scheme}://{host}/m/{machine.id}/screen#{code}"
    return JSONResponse({"url": url, "expiresAt": wire.stamp(ends)})


def redeem(state, code: str, now: datetime) -> str | None:
    """The link session's cookie for a live code, which this spends."""
    held = state.links.pop(digest(code), None)
    if held is None or held[2] <= now:
        return None
    return make_link(state.token, held[0], held[1], now)
