import asyncio
import hashlib
import logging
import re
from collections.abc import Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime
from hmac import compare_digest

from fastapi import Request
from starlette.routing import Match

from hostbox.api.errors import ApiError
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.types import TokenScope as Scope

LOOPBACK = ("127.0.0.1:8817", "localhost:8817")
PUBLIC = (("GET", "/healthz"), ("POST", "/v1/pair"))
NOT_FROM_A_PAGE = ("none", "same-origin")
MCP = "/mcp"
UPLOAD = re.compile(r"/v1/machines/[^/]+/files")
OWNER_FORM = re.compile(r"hbo_[A-Za-z0-9_-]{43}")
CALLER: ContextVar[t.Token | None] = ContextVar("CALLER")
# uvicorn prints this logger at INFO, and the root logger prints only warnings.
LOG = logging.getLogger("uvicorn.error")
ENDED = "the token is wrong, revoked, or expired"
TOKEN_POLL_SECONDS = 0.05
HOLDER = "hostbox.holder"
OWNER = frozenset()
ALL = frozenset({Scope.ALL})
WIDE = frozenset({Scope.OWN, Scope.ALL})
ANY = frozenset(Scope)
ONE = "/v1/machines/{id}"
MACHINE_MAY_NOT_SET = ("deleteAfterSeconds", "egress", "secrets")
RULES = {
    **dict.fromkeys((
        "GET /healthz", "POST /v1/pair", "POST /v1/admin/pair", "GET /metrics",
        "POST /v1/admin/gc", "POST /v1/admin/tokens", "GET /v1/admin/tokens",
        "DELETE /v1/admin/tokens/{id}",
    ), OWNER),
    **dict.fromkeys(("POST /v1/admin/reap", "POST /v1/admin/drain"), ALL),
    **dict.fromkeys((
        "GET /v1/host", "GET /v1/pool", "GET /v1/templates", "POST /v1/machines",
        "GET /v1/machines", f"DELETE {ONE}",
        "GET /v1/snapshots", "GET /v1/snapshots/{id}", "DELETE /v1/snapshots/{id}",
        "GET /v1/events/stream", "GET /v1/operations",
    ), WIDE),
    **dict.fromkeys((
        "GET /v1/operations/{id}", f"GET {ONE}", f"PATCH {ONE}", f"GET {ONE}/metrics",
        f"POST {ONE}/snapshots",
        f"POST {ONE}/start", f"POST {ONE}/stop", f"POST {ONE}/suspend",
        f"POST {ONE}/resume", f"PUT {ONE}/activity-leases/{{leaseId}}",
        f"DELETE {ONE}/activity-leases/{{leaseId}}", f"POST {ONE}/exec",
        f"GET {ONE}/files", f"PUT {ONE}/files", f"GET {ONE}/files/content",
    ), ANY),
}  # fmt: skip


def refuse_a_browser(request: Request) -> None:
    if "origin" in request.headers:
        said = "hostboxd takes no browser requests: send no Origin header"
        raise ApiError(Http.PERMISSION_DENIED, said)
    site = request.headers.get("sec-fetch-site", "none")
    if site not in NOT_FROM_A_PAGE:
        said = f"hostboxd takes no browser requests: Sec-Fetch-Site is {site!r}"
        raise ApiError(Http.PERMISSION_DENIED, said)


def has_body(request: Request) -> bool:
    headers = request.headers
    return "transfer-encoding" in headers or headers.get("content-length", "0") != "0"


def require_json(request: Request) -> None:
    if not has_body(request):
        return
    if request.method == "PUT" and UPLOAD.fullmatch(request.url.path):
        return
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind != "application/json":
        said = f"send a body with Content-Type: application/json, not {kind!r}"
        raise ApiError(Http.PERMISSION_DENIED, said)


def resolve(request: Request, value: str) -> t.Token:
    digest = hashlib.sha256(value.encode()).hexdigest()
    now = datetime.now(UTC)
    with request.app.state.store.transaction() as tx:
        token = tx.token_by_hash(digest)
        if token is None or not tx.token_live(token.id, now):
            raise ApiError(Http.INVALID_KEY, ENDED)
        tx.token_used(token.id, now)
    return token


def refuse_by_route(request: Request, token: t.Token) -> None:
    for route in request.app.routes:
        if route.matches(request.scope)[0] is Match.FULL:
            called = f"{request.method} {route.path}"
            if token.scope not in RULES.get(called, OWNER):
                said = f"a token of scope {token.scope} may not call {called}"
                raise ApiError(Http.PERMISSION_DENIED, said)


def caller_id() -> t.TokenId | None:
    token = CALLER.get()
    return token.id if token else None


def refuse_an_ended_caller(tx) -> None:
    """For a request that runs on past the check that admitted it."""
    id = caller_id()
    if id and not tx.token_live(id, datetime.now(UTC)):
        raise ApiError(Http.INVALID_KEY, ENDED)


def refuse_an_ended_answer(request: Request) -> None:
    """What a request learned goes nowhere once its token has ended."""
    if caller_id():
        with request.app.state.store.transaction() as tx:
            refuse_an_ended_caller(tx)


@contextmanager
def acting(opened):
    """Every write a request makes opens here, on store.transaction() or
    store.records(). A token that ended since it was admitted commits nothing."""
    with opened as tx:
        refuse_an_ended_caller(tx)
        yield tx


def refuse_to_act(store) -> None:
    """For a write outside the store. Do not await before making it."""
    with acting(store.transaction()):
        pass


async def token_ended(store, id: t.TokenId | None) -> None:
    """Returns when the token ends. The owner's, None here, does not."""
    if id is None:
        await asyncio.Event().wait()
    while True:
        with store.transaction() as tx:
            if not tx.token_live(id, datetime.now(UTC)):
                return
        await asyncio.sleep(TOKEN_POLL_SECONDS)


def owned_by() -> t.TokenId | None:
    """What reads says of own, for a listing cut down in SQL. None sees it all. A
    machine token has no such route, and if it did it would match no row."""
    token = CALLER.get()
    return token.id if token and token.scope is not Scope.ALL else None


def reads(token: t.Token | None, row, of: t.Machine | None = None) -> bool:
    """The one rule of what a caller may read. `of` is the machine of an operation
    or an event. The owner and `all` read everything. `own` reads the machines and
    snapshots it made, and the operations and events of those machines. `machine`
    reads its machine and the operations it asked for."""
    if token is None or token.scope is Scope.ALL:
        return True
    if token.scope is Scope.MACHINE:
        if isinstance(row, t.Operation):
            return row.token_id == token.id
        return isinstance(row, t.Machine) and row.id == token.machine_id
    made = of if isinstance(row, t.Operation | t.Event) else row
    return made is not None and made.token_id == token.id


def sees(row, of: t.Machine | None = None) -> bool:
    return reads(CALLER.get(), row, of)


def refuse_beyond_a_machine(body) -> None:
    """A machine token may not delete its machine or widen what it reaches. The
    field is refused whatever its value, null included."""
    token = CALLER.get()
    if token is None or token.scope is not Scope.MACHINE:
        return
    for name in MACHINE_MAY_NOT_SET:
        if name in body.model_fields_set:
            said = f"a token of scope machine may not set {name}"
            raise ApiError(Http.PERMISSION_DENIED, said)


def refuse_past_limit(tx) -> None:
    token = CALLER.get()
    if token and token.scope is Scope.OWN:
        held = tx.count_machines_of(token.id)
        if held >= token.max_machines:
            said = f"this token's machine limit is reached: it holds {held}"
            raise ApiError(Http.QUOTA_EXCEEDED, said)


def owner_token(state) -> str:
    """Read again when its file changes, so rotate-owner takes hold with no
    restart. A file that is not a whole token leaves the last one in place. A
    new token voids the pairing code, which was made to hand out the old one."""
    with suppress(OSError):
        found = state.token_file and state.token_file.stat()
        seen = found and (found.st_ino, found.st_mtime_ns)
        if seen and seen != state.token_seen:
            text = state.token_file.read_text()
            if OWNER_FORM.fullmatch(text):
                if text != state.token:
                    state.pairing.void()
                state.token, state.token_seen = text, seen
    return state.token


def admit(
    request: Request, token: str, allowed_hosts: tuple[str, ...], counted: Callable
) -> None:
    host = request.headers.get("host", "").lower()
    if host not in LOOPBACK + allowed_hosts:
        raise ApiError(Http.PERMISSION_DENIED, f"Host {host!r} is not allowed")
    refuse_a_browser(request)
    require_json(request)
    CALLER.set(None)
    if (request.method, request.url.path) in PUBLIC:
        return
    header = request.headers.get("authorization")
    if header is None:
        raise ApiError(Http.MISSING_KEY, "send Authorization: Bearer <token>")
    if header.startswith("Bearer hba_"):
        agent = resolve(request, header.removeprefix("Bearer "))
        CALLER.set(agent)
        request.scope[HOLDER] = agent.id
        if request.url.path == MCP:
            LOG.info("POST /mcp %s by token %s", request.state.id, agent.id)
        counted(request)
        if request.url.path == MCP:
            return None
        return refuse_by_route(request, agent)
    if not compare_digest(header.encode(), f"Bearer {token}".encode()):
        raise ApiError(Http.INVALID_KEY, "the token is wrong")
    if request.url.path == MCP:
        said = "/mcp takes an agent token, never the owner token"
        raise ApiError(Http.PERMISSION_DENIED, said)
