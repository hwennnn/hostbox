"""Bound request rates, concurrency and body sizes."""

import asyncio
import re
import secrets
from collections import Counter, OrderedDict, deque
from collections.abc import Callable
from math import ceil
from time import monotonic

from fastapi import Request

from hostbox.api.auth import CALLER, MCP, SESSION_KEY, UPLOAD
from hostbox.api.errors import ApiError
from hostbox.domain.errors import HttpErrorCode as Http

MINUTE = 60
PER_MINUTE = 600
IN_FLIGHT = 8
STREAMS = 16
FAILS_PER_ADDRESS = 10
FAILS_IN_ALL = 100
JSON_BODY = 2**20
PAIR_BODY = 2**10
EXEC_BODY = 8 * 2**20
MCP_BODY = 2 * 2**20
FAILED = (Http.MISSING_KEY, Http.INVALID_KEY)
STREAM = ("GET", "/v1/events/stream")
PAIR = "/v1/pair"
SESSION = "/v1/session"
EXEC = re.compile(r"/v1/machines/[^/]+/exec")
RUN_ENDS = re.compile(r"/v1/runs/[^/]+/events")
RELEASE = "hostbox.release"
WITHIN = "x-hostbox-within"
ENDED = "hostbox.ended"
BODY_SECONDS = 30


def retry_seconds(left: float) -> int:
    # A float deadline minus its start can exceed a minute by a fraction of a tick.
    return min(MINUTE, ceil(left))


class Window:
    """At most `most` marks in any minute."""

    def __init__(self, most: int) -> None:
        self.marks: deque[float] = deque(maxlen=most)
        self.barred = 0.0

    def wait(self, now: float) -> int:
        """Seconds until there is room for one more mark, 0 when there is."""
        full = len(self.marks) == self.marks.maxlen
        left = self.marks[0] + MINUTE - now if full else 0
        return retry_seconds(left) if left > 0 else 0

    def mark(self, now: float) -> None:
        """Marks a failure, and bars for a minute once a minute holds too many."""
        if self.wait(now) and self.barred <= now:
            self.barred = now + MINUTE
        self.marks.append(now)


class Limits:
    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.rates = OrderedDict[str, Window]()
        self.held = {False: Counter[str](), True: Counter[str]()}
        self.everyone = Window(FAILS_IN_ALL)
        self.fails = OrderedDict[str, Window]()
        self.within: dict[str, str] = {}

    def failed(self, request: Request, error: ApiError) -> ApiError:
        """What a request with no good token answers: its own error, or 429 while
        its address, or every address together, is past its count of wrong
        tokens. A request with no token at all is not counted."""
        # uvicorn has put the forwarded address here, for a proxy on loopback.
        address = request.client.host if request.client else ""
        now = self.clock()
        self.forget(now)
        if error.code is Http.INVALID_KEY:
            self.everyone.mark(now)
        if error.code is Http.INVALID_KEY and self.everyone.barred <= now:
            window = self.fails.setdefault(address, Window(FAILS_PER_ADDRESS))
            self.fails.move_to_end(address)
            window.mark(now)
        own = self.fails.get(address)
        left = max(own.barred if own else 0, self.everyone.barred) - now
        if left <= 0:
            return error
        said = "too many token checks failed; send a good token"
        return ApiError(
            Http.QUOTA_EXCEEDED, said, True, retry_after=retry_seconds(left)
        )

    def forget(self, now: float) -> None:
        """Drops each address whose last failure is a minute old, and each token
        whose last request is, oldest first. Its bar or its wait ended with that
        minute. An address is kept only while the count over all addresses is
        not past, so at most that many are kept."""
        for windows in (self.fails, self.rates):
            while windows:
                key, window = next(iter(windows.items()))
                if window.marks[-1] > now - MINUTE:
                    break
                del windows[key]

    def hold(self, request: Request) -> None:
        """Spends an agent token's rate, then refuses it or holds a call. What it
        holds is let go when the answer is sent, by `Release`. A call at /mcp is one
        request and one call in flight, and the requests its tool makes are none.
        A dashboard session spends no rate, and holds only its event streams."""
        token = CALLER.get()
        stream = (request.method, request.url.path) == STREAM or bool(
            request.method == "GET" and RUN_ENDS.fullmatch(request.url.path)
        )
        if token is None:
            if stream and (session := request.scope.get(SESSION_KEY)):
                self.keep(request, f"session {session}", stream)
            return
        now, id = self.clock(), token.id
        if self.within.get(request.headers.get(WITHIN, "")) == id:
            return
        self.forget(now)
        rate = self.rates.setdefault(id, Window(PER_MINUTE))
        if wait := rate.wait(now):
            said = f"this token passed {PER_MINUTE} requests a minute"
            raise ApiError(Http.QUOTA_EXCEEDED, said, True, retry_after=wait)
        rate.marks.append(now)
        self.rates.move_to_end(id)
        self.keep(request, id, stream)

    def keep(self, request: Request, id: str, stream: bool) -> None:
        held, most = self.held[stream], STREAMS if stream else IN_FLIGHT
        if held[id] >= most:
            what = "event streams open" if stream else "calls in flight"
            who = "session" if id.startswith("session ") else "token"
            said = f"this {who} has {most} {what}; let one finish"
            raise ApiError(Http.CONCURRENCY_LIMIT, said, True)
        held[id] += 1
        if request.url.path == MCP:
            request.scope[WITHIN] = key = secrets.token_urlsafe(32)
            self.within[key] = id

        def release() -> None:
            held[id] -= 1
            if not held[id]:
                del held[id]
            self.within.pop(request.scope.get(WITHIN), None)

        request.scope[RELEASE] = release


class Release:
    """Outside all but the request lines: it returns once the whole answer is sent
    or lost."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self.app(scope, receive, send)
        finally:
            if release := scope.pop(RELEASE, None):
                release()


def body_cap(scope) -> int | None:
    if scope["type"] != "http":
        return None
    if scope["method"] == "PUT" and UPLOAD.fullmatch(scope["path"]):
        return None
    if scope["path"] in (MCP, PAIR, SESSION):
        return MCP_BODY if scope["path"] == MCP else PAIR_BODY
    return EXEC_BODY if EXEC.fullmatch(scope["path"]) else JSON_BODY


def size(most: int) -> str:
    return f"{most >> 20} MiB" if most >= 2**20 else f"{most >> 10} KiB"


def unended(request: Request) -> bool:
    """Whether the request has a body not yet read to its end. An answer sent
    then closes the connection, so the server does not read the rest."""
    sent = request.headers.get("content-length", "0") != "0"
    sent = sent or "transfer-encoding" in request.headers
    return sent and not request.scope.get(ENDED)


class BodyCap:
    """Inside the token check, so it counts only what a handler reads. The read
    that passes the cap, or a body not whole `BODY_SECONDS` after its first read,
    is answered at once, and the rest is never read: the answer closes the
    connection, by `unended`."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        most, read, deadline = body_cap(scope), 0, None

        async def counted():
            nonlocal read, deadline
            if most is None or scope.get(ENDED):
                message = await receive()
            else:
                deadline = deadline or asyncio.get_running_loop().time() + BODY_SECONDS
                try:
                    async with asyncio.timeout_at(deadline):
                        message = await receive()
                except TimeoutError:
                    said = f"a body must arrive within {BODY_SECONDS} seconds"
                    raise ApiError(Http.BAD_REQUEST, said) from None
            scope[ENDED] = scope.get(ENDED) or not message.get("more_body")
            read += len(message.get("body", b""))
            if most is not None and read > most:
                said = f"a JSON body here must be at most {size(most)}"
                raise ApiError(Http.TOO_LARGE, said)
            return message

        await self.app(scope, counted, send)
