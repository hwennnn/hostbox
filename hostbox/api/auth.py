"""Authenticate callers and enforce browser, origin and route restrictions."""

import asyncio
import hashlib
import hmac
import ipaddress
import logging
import re
import secrets
from collections.abc import Callable
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from hmac import compare_digest

from fastapi import Request
from starlette.requests import HTTPConnection
from starlette.routing import Match

from hostbox.api.errors import ApiError
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.types import TokenScope as Scope

AUTHORIZE, TOKEN, REGISTER = "/authorize", "/token", "/register"
RESOURCE = "/.well-known/oauth-protected-resource"
SERVER = "/.well-known/oauth-authorization-server"
SIGN_IN = (
    ("GET", RESOURCE), ("GET", f"{RESOURCE}/mcp"), ("GET", SERVER),
    ("POST", REGISTER), ("GET", AUTHORIZE), ("POST", AUTHORIZE), ("POST", TOKEN),
)
PUBLIC = (("GET", "/healthz"), ("POST", "/v1/pair"), ("POST", "/v1/session"), *SIGN_IN)
FORMS = (AUTHORIZE, TOKEN)
PAGES = re.compile(r"/|/m/[^/]+(?:/screen)?")
COOKIE = "hostbox_session"
SESSION_SECONDS = 30 * 24 * 3600
LINK, LINK_SECONDS = "hostbox_link", 12 * 3600
NOT_FROM_A_PAGE = ("none", "same-origin")
MCP = "/mcp"
UPLOAD = re.compile(r"/v1/machines/[^/]+/files")
OWNER_FORM = re.compile(r"hbo_[A-Za-z0-9_-]{43}")
CALLER: ContextVar[t.Token | None] = ContextVar("CALLER")
# uvicorn prints this logger at INFO, and the root logger prints only warnings.
LOG = logging.getLogger(__name__)
ENDED = "the token is wrong, revoked, or expired"
TOKEN_POLL_SECONDS = 0.05
HOLDER = "hostbox.holder"
SESSION_KEY = "hostbox.session"
OWNER_BEARER = "hostbox.owner"
OWNER = frozenset()
PAIRED = frozenset({Scope.OWNER})
ALL = frozenset({Scope.ALL, Scope.OWNER})
WIDE = frozenset({Scope.OWN, Scope.ALL, Scope.OWNER})
ANY = frozenset(Scope)
EVERYTHING = (Scope.ALL, Scope.OWNER)
ONE = "/v1/machines/{id}"
MACHINE_MAY_NOT_SET = ("deleteAfterSeconds", "egress", "secrets")
RULES = {
    **dict.fromkeys((
        "GET /healthz", "POST /v1/pair", "POST /v1/session", "GET /",
        "POST /v1/admin/pair", "GET /metrics", "POST /v1/admin/gc",
        "POST /v1/machines/{id}/access", "GET /m/{id}", "GET /m/{id}/screen",
        "GET /web/{name}",
    ), OWNER),
    **dict.fromkeys((
        "POST /v1/admin/tokens", "GET /v1/admin/tokens",
        "DELETE /v1/admin/tokens/{id}", "PUT /v1/secrets/{name}",
    ), PAIRED),
    **dict.fromkeys((
        "POST /v1/admin/reap", "POST /v1/admin/drain", "GET /v1/secrets",
        "DELETE /v1/secrets/{name}", "GET /v1/audit",
    ), ALL),
    **dict.fromkeys((
        "GET /v1/host", "GET /v1/pool", "GET /v1/templates", "POST /v1/machines",
        "GET /v1/machines", f"DELETE {ONE}", f"POST {ONE}/fork",
        "GET /v1/snapshots", "DELETE /v1/snapshots/{id}",
        "GET /v1/events/stream", "GET /v1/operations", "POST /v1/runs",
        "GET /v1/runs/{id}", "DELETE /v1/runs/{id}", "GET /v1/runs/{id}/events",
    ), WIDE),
    **dict.fromkeys((
        "GET /v1/operations/{id}", "GET /v1/snapshots/{id}", f"GET {ONE}",
        f"PATCH {ONE}", f"GET {ONE}/metrics", f"POST {ONE}/snapshots",
        f"POST {ONE}/start", f"POST {ONE}/stop", f"POST {ONE}/suspend",
        f"POST {ONE}/resume", f"PUT {ONE}/activity-leases/{{leaseId}}",
        f"DELETE {ONE}/activity-leases/{{leaseId}}", f"POST {ONE}/exec",
        f"GET {ONE}/files", f"PUT {ONE}/files", f"GET {ONE}/files/content",
        f"GET {ONE}/egress",
    ), ANY),
}  # fmt: skip


def loopback(port: int) -> tuple[str, ...]:
    """The Host names loopback reaches hostboxd by, on the port it serves. A
    browser leaves out port 80, so on 80 the bare names are the same host."""
    names = (f"127.0.0.1:{port}", f"localhost:{port}")
    return names + ("127.0.0.1", "localhost") if port == 80 else names


def names_loopback(name: str) -> bool:
    if name.startswith("["):
        host = name[1:].partition("]")[0]
    else:
        host = name if name.count(":") > 1 else name.partition(":")[0]
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def admitted(port: int, allowed: tuple[str, ...]) -> tuple[tuple[str, ...], ...]:
    """The loopback names, and every Host hostboxd takes, for the HTTP and the
    WebSocket check alike. A configured name may not reopen loopback on a port
    hostboxd does not serve, so one that names loopback stops the app."""
    names = loopback(port)
    for entry in allowed:
        if names_loopback(entry) and entry not in names:
            only = ", ".join(names)
            said = f"[server] allowed_hosts entry {entry!r} names loopback"
            raise ValueError(f"{said}, which hostboxd answers only as {only}")
    return names, names + allowed


def check_host(connection: HTTPConnection) -> None:
    host = connection.headers.get("host", "").lower()
    if host not in connection.app.state.names:
        raise ApiError(Http.PERMISSION_DENIED, f"Host {host!r} is not allowed")


def origin(connection: HTTPConnection) -> str:
    """hostboxd's own origin, under the name it was reached by: loopback is
    plain http, and any other admitted name comes through tailscale serve,
    which ends TLS, so its page is https. A browser's Origin leaves out the
    scheme's default port."""
    host = connection.headers.get("host", "").lower()
    local = host in connection.app.state.loopback
    scheme, default = ("http", ":80") if local else ("https", ":443")
    return f"{scheme}://{host.removesuffix(default)}"


def challenge(connection: HTTPConnection) -> str:
    """What a 401 at /mcp answers in WWW-Authenticate: where the sign-in is."""
    return f'Bearer resource_metadata="{origin(connection)}{RESOURCE}{MCP}"'


def own_origin(request: Request) -> bool:
    """The dashboard's own page, and the consent page."""
    return request.url.path != MCP and request.headers.get("origin") == origin(request)


def refuse_a_browser(request: Request) -> None:
    if "origin" in request.headers and not own_origin(request):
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
    if request.method == "POST" and request.url.path in FORMS:
        return  # OAuth's own form bodies, which their handlers parse
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind != "application/json":
        said = f"send a body with Content-Type: application/json, not {kind!r}"
        raise ApiError(Http.PERMISSION_DENIED, said)


def resolve(request: Request, value: str) -> t.Token:
    digest = hashlib.sha256(value.encode()).hexdigest()
    now = datetime.now(UTC)
    with request.app.state.store.read() as tx:
        token = tx.token_by_hash(digest)
        if token is None or not tx.token_live(token.id, now):
            raise ApiError(Http.INVALID_KEY, ENDED)
    if token.last_used is None or token.last_used <= now - timedelta(minutes=1):
        request.state.used = token.id, now
    return token


def note_use(request: Request) -> None:
    """When an agent token was last used, noted at most once a minute. No answer
    reports it, so no answer waits for its commit or its sync."""
    if used := getattr(request.state, "used", None):
        store = request.app.state.store
        with store.unpromised():
            store.later(lambda tx: tx.token_used(*used))


def refuse_by_route(request: Request, token: t.Token) -> None:
    for route in request.app.routes:
        if route.matches(request.scope)[0] is Match.FULL:
            called = f"{request.method} {route.path}"
            if token.scope not in RULES.get(called, OWNER):
                said = f"a token of scope {token.scope} may not call {called}"
                raise ApiError(Http.PERMISSION_DENIED, said)


def by_the_owner_token(request: Request) -> bool:
    """The bearer owner token itself, not the dashboard's cookie."""
    return request.scope.get(OWNER_BEARER, False)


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
        with request.app.state.store.read() as tx:
            refuse_an_ended_caller(tx)


@contextmanager
def acting(opened):
    """Every exec record a request writes, and every read before a write outside
    the store, opens here. A token that ended since it was admitted acts on nothing."""
    with opened as tx:
        refuse_an_ended_caller(tx)
        yield tx


async def acted(store, step, then=None, *, records: bool = False):
    """Every durable write a request makes runs here, off the event loop. A token
    that ended since it was admitted commits nothing."""

    def checked(tx):
        refuse_an_ended_caller(tx)
        return step(tx)

    return await store.write(checked, then, records=records)


def refuse_to_act(store) -> None:
    """For a write outside the store. Do not await before making it."""
    with acting(store.read()):
        pass


async def token_ended(store, id: t.TokenId | None) -> None:
    """Returns when the token ends. The owner's, None here, does not."""
    if id is None:
        await asyncio.Event().wait()
    while True:
        with store.read() as tx:
            if not tx.token_live(id, datetime.now(UTC)):
                return
        await asyncio.sleep(TOKEN_POLL_SECONDS)


def owned_by() -> t.TokenId | None:
    """What reads says of own, for a listing cut down in SQL. None sees it all. A
    machine token has no such route, and if it did it would match no row."""
    token = CALLER.get()
    return token.id if token and token.scope not in EVERYTHING else None


def reads(token: t.Token | None, row, of: t.Machine | None = None) -> bool:
    """The one rule of what a caller may read. `of` is the machine of an operation
    or an event. The owner and `all` read everything. `own` reads the machines and
    snapshots it made, and the operations and events of those machines. `machine`
    reads its machine, and the operations it asked for and the snapshots it saved."""
    if token is None or token.scope in EVERYTHING:
        return True
    if token.scope is Scope.MACHINE:
        if isinstance(row, t.Operation | t.Snapshot):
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


def refuse_beyond_the_template(body, template) -> None:
    token = CALLER.get()
    if not (token and token.scope is Scope.OWN and body.egress):
        return
    beyond = [x for x in body.egress.hosts if x not in template.egress_hosts]
    if beyond:
        said = f"a token of scope own may not add an egress host: {beyond[0]}"
        raise ApiError(Http.PERMISSION_DENIED, f"{said} is not in {template.id}'s list")


def refuse_naming_a_secret(body) -> None:
    token = CALLER.get()
    if token and token.scope is Scope.OWN and body.secrets:
        said = "a token of scope own may not name a secret"
        raise ApiError(Http.PERMISSION_DENIED, said)


def refuse_past_limit(tx, adding: int = 1) -> None:
    token = CALLER.get()
    if token and token.scope is Scope.OWN:
        held = tx.count_machines_of(token.id)
        if held + adding > token.max_machines:
            said = f"this token's machine limit is reached: it holds {held} "
            said += f"of {token.max_machines}"
            raise ApiError(Http.QUOTA_EXCEEDED, said)


def jar(install_id: str) -> tuple[str, str]:
    """The session's and the watch link's cookie names for this install. A
    browser keeps cookies by host name, not port, so every page on loopback
    shares one jar: a name of its own keeps another host's sign-in from
    replacing this one's, and lets each read only its own."""
    short = hashlib.sha256(f"hostbox cookie {install_id}".encode()).hexdigest()[:8]
    return f"{COOKIE}_{short}", f"{LINK}_{short}"


def session_mac(token: str, rest: str) -> str:
    return hmac.new(token.encode(), f"{COOKIE} {rest}".encode(), "sha256").hexdigest()


def make_session(token: str, now: datetime) -> str:
    """Signed with the owner token, so rotate-owner ends every session."""
    rest = f"{int(now.timestamp()) + SESSION_SECONDS}.{secrets.token_urlsafe(16)}"
    return f"{rest}.{session_mac(token, rest)}"


def session_live(value: str | None, token: str, now: datetime) -> bool:
    rest, _, mac = (value or "").rpartition(".")
    until = rest.partition(".")[0]
    if not until.isdecimal() or int(until) <= now.timestamp():
        return False
    return compare_digest(mac.encode(), session_mac(token, rest).encode())


def linked(session: str | None) -> bool:
    """A session a watch link opened, as SESSION_KEY holds it."""
    return bool(session) and session.startswith("w.")


def make_link(token: str, machine: str, minted: str, now: datetime) -> str:
    until = int(now.timestamp()) + LINK_SECONDS
    rest = f"w.{until}.{machine}.{minted}.{secrets.token_urlsafe(16)}"
    return f"{rest}.{session_mac(token, rest)}"


def link_live(state, session: str, now: datetime) -> bool:
    """A watch link's session before its hours end, while its token lives."""
    _, until, _, minted, _ = (session.split(".") + [""] * 5)[:5]
    if not until.isdecimal() or int(until) <= now.timestamp():
        return False
    owner_token(state)  # a rotation since the link was made ends it
    if int(until) - LINK_SECONDS < getattr(state, "owner_since", 0):
        return False
    with state.store.read() as tx:
        return minted == "owner" or tx.token_live(minted, now)


async def link_ended(state, session: str) -> None:
    """Returns when a watch link's session ends."""
    while link_live(state, session, datetime.now(UTC)):
        await asyncio.sleep(TOKEN_POLL_SECONDS)


def by_link(request: Request, token: str) -> None:
    """One machine's viewer, while the token that made the link lives."""
    rest, _, mac = request.cookies[request.app.state.link].rpartition(".")
    machine, path = (rest.split(".") + [""] * 3)[2], request.url.path
    live = linked(rest) and link_live(request.app.state, rest, datetime.now(UTC))
    live = live and compare_digest(mac.encode(), session_mac(token, rest).encode())
    mine = f"/v1/machines/{machine}"
    seen = (f"GET /m/{machine}/screen", f"GET {mine}", f"POST {mine}/access",
            f"POST {mine}/desktop")  # fmt: skip
    asked = f"{request.method} {path}"
    if not live or (asked not in seen and not asked.startswith("GET /web/")):
        if request.method == "GET" and PAGES.fullmatch(path):
            return
        if not live:
            said = "this watch link has ended; ask for a new one"
            raise ApiError(Http.INVALID_KEY, said)
        said = "a watch link opens one machine's screen and nothing else"
        raise ApiError(Http.PERMISSION_DENIED, said)
    if request.method != "GET" and not own_origin(request):
        said = "a change on the dashboard's cookie must come from its own page"
        raise ApiError(Http.PERMISSION_DENIED, said)
    request.state.signed_in = True
    request.scope[SESSION_KEY] = rest


def by_cookie(request: Request, token: str) -> None:
    state, cookies = request.app.state, request.cookies
    value = cookies.get(state.cookie)
    if state.link in cookies and not session_live(value, token, datetime.now(UTC)):
        return by_link(request, token)
    page = request.method == "GET" and PAGES.fullmatch(request.url.path)
    if value is None and not page:
        # Another host's cookie, or one under the bare name: a browser's.
        if not any(name.startswith("hostbox_") for name in cookies):
            raise ApiError(Http.MISSING_KEY, "send Authorization: Bearer <token>")
    if not session_live(value, token, datetime.now(UTC)):
        if page:
            return
        said = "the dashboard session has ended; sign in again"
        raise ApiError(Http.INVALID_KEY, said)
    if request.url.path == MCP:
        said = "/mcp takes an agent token, never the dashboard's cookie"
        raise ApiError(Http.PERMISSION_DENIED, said)
    if request.method not in ("GET", "HEAD") and not own_origin(request):
        said = "a change on the dashboard's cookie must come from its own page"
        raise ApiError(Http.PERMISSION_DENIED, said)
    request.state.signed_in = True
    request.scope[SESSION_KEY] = value.rpartition(".")[0]


def owner_token(state) -> str:
    """Read again when its file changes, so rotate-owner takes hold with no
    restart. A file that is not a whole token leaves the last one in place. A
    new token voids the pairing code, which was made to hand out the old one,
    and every unused watch link code, and every watch link made before it."""
    with suppress(OSError):
        found = state.token_file and state.token_file.stat()
        seen = found and (found.st_ino, found.st_mtime_ns)
        if seen and seen != state.token_seen:
            text = state.token_file.read_text()
            if OWNER_FORM.fullmatch(text):
                if text != state.token:
                    state.pairing.void()
                    state.links.clear()
                    state.owner_since = datetime.now(UTC).timestamp()
                state.token, state.token_seen = text, seen
    return state.token


def followed(request: Request) -> bool:
    """A link to a page followed from another site's page, such as a chat, or
    from the file hostbox open hands the browser: a top-level GET of a page that
    changes nothing and, with no session, holds nothing until its own page
    spends the code in its fragment."""
    headers = request.headers
    return (
        request.method == "GET"
        and (PAGES.fullmatch(request.url.path) or request.url.path == AUTHORIZE)
        and headers.get("sec-fetch-site", "none") not in NOT_FROM_A_PAGE
        and headers.get("sec-fetch-mode") == "navigate"
        and headers.get("sec-fetch-dest") == "document" and "origin" not in headers
    )  # fmt: skip


def admit(request: Request, token: str, counted: Callable) -> None:
    check_host(request)
    CALLER.set(None)
    request.state.signed_in = False
    if followed(request):
        return  # The sign-in form, whatever cookie came with it.
    refuse_a_browser(request)
    require_json(request)
    if (request.method, request.url.path) in PUBLIC:
        return
    header = request.headers.get("authorization")
    if header is None:
        by_cookie(request, token)
        return counted(request)
    if header.startswith("Bearer hba_"):
        agent = resolve(request, header.removeprefix("Bearer "))
        CALLER.set(agent)
        request.scope[HOLDER] = agent.id
        if request.url.path == MCP and agent.scope is Scope.OWNER:
            said = "/mcp takes an agent token, never one of scope owner"
            raise ApiError(Http.PERMISSION_DENIED, said)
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
    request.state.signed_in = True
    request.scope[OWNER_BEARER] = True
