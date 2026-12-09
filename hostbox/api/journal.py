"""The one source of request lines. What a request changed is in the events and
operations the API serves, so one that answered below 400 is a line only at DEBUG.
A failed one is a line at INFO, or at ERROR for a 5xx, at most `LINES_PER_MINUTE`
of each in any minute, so a client hammering with a wrong token cannot fill the
journal."""

import logging
from collections import deque
from time import monotonic

from hostbox.api.auth import HOLDER, OWNER_BEARER, SESSION_KEY, linked

LOG = logging.getLogger("hostbox.api.requests")
LINES_PER_MINUTE = 60
MINUTE = 60
PATH_CHARS = 160
# A browser asks for an icon that the pages do not name.
QUIET = {("GET", "/favicon.ico", 404)}
STARTS = ("http.response.start", "websocket.http.response.start")
ENDS = ("http.response.body", "websocket.http.response.body")


class Logged:
    """The outermost layer, so a line has the status the client got. It is written
    as the last of the answer goes out, so a stream's is written when it ends."""

    def __init__(self, app) -> None:
        self.app = app
        self.marks = {lv: deque[float](maxlen=LINES_PER_MINUTE) for lv in LEVELS}
        self.left_out = dict.fromkeys(LEVELS, 0)

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        began, seen = monotonic(), {"status": 500, "id": "-"}

        def written() -> None:
            if not seen.get("written"):
                seen["written"] = True
                self.write(scope, seen["status"], seen["id"], monotonic() - began)

        async def sending(message) -> None:
            if message["type"] in STARTS:
                seen["status"] = message["status"]
                headers = dict(message.get("headers") or ())
                seen["id"] = headers.get(b"x-request-id", b"-").decode()
            elif message["type"] == "websocket.accept":
                seen["status"] = 101
            elif message["type"] == "websocket.close" and seen["status"] != 101:
                seen["status"] = 403  # What the server answers to one not let in.
            elif message["type"] in ENDS and not message.get("more_body"):
                written()
            await send(message)

        try:
            await self.app(scope, receive, sending)
        finally:
            written()

    def write(self, scope, status: int, id: str, seconds: float) -> None:
        method = scope.get("method", "GET")
        level = logging.DEBUG
        if (method, scope["path"], status) not in QUIET and status >= 400:
            level = logging.ERROR if status >= 500 else logging.INFO
        if not LOG.isEnabledFor(level):
            return
        path = scope["path"]
        path = path[:PATH_CHARS] + "…" if len(path) > PATH_CHARS else path
        said = f"{method} {path} {status} {seconds * 1000:.0f} ms {id}{by(scope)}"
        if level > logging.DEBUG and not LOG.isEnabledFor(logging.DEBUG):
            marks, now = self.marks[level], monotonic()
            if len(marks) == marks.maxlen and marks[0] > now - MINUTE:
                self.left_out[level] += 1
                return
            marks.append(now)
            if left := self.left_out[level]:
                said += f"; {left} lines like it were left out in the minute before"
                self.left_out[level] = 0
        LOG.log(level, "%s", said)


LEVELS = (logging.INFO, logging.ERROR)


def by(scope) -> str:
    """Who asked: a token's id, never its value."""
    if holder := scope.get(HOLDER):
        return f" by token {holder}"
    if linked(scope.get(SESSION_KEY)):
        return " by a watch link"
    if scope.get(OWNER_BEARER) or scope.get(SESSION_KEY):
        return " by the owner"
    return ""
