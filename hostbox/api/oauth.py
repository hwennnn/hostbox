"""hostboxd as the OAuth authorization server of its own /mcp. What a sign-in
gets is an agent token of scope own, so `hostbox token ls` lists each one and
`hostbox token revoke` ends it."""

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hmac import compare_digest
from html import escape
from socket import gethostname
from time import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from hostbox.api import cimd, wire
from hostbox.api.auth import (
    AUTHORIZE,
    MCP,
    REGISTER,
    RESOURCE,
    SERVER,
    TOKEN,
    origin,
    owner_token,
)
from hostbox.api.lookup import ulid
from hostbox.api.tokens import mint
from hostbox.web import page

CODE_SECONDS = 60
KEPT_SECONDS = 600  # a spent code is remembered, so a second use ends its sign-in
ACCESS_SECONDS = 3600
GRANT_DAYS = 90
MACHINES = 4
MOST_URIS, URI_MOST, NAME_MOST = 5, 512, 64
LOCAL = ("127.0.0.1", "::1", "localhost")
NETLOC = re.compile(r"[A-Za-z0-9.:\[\]-]+")
PKCE = re.compile(r"[A-Za-z0-9._~-]{43,128}")
CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
ASKED = ("client_id", "redirect_uri", "response_type", "code_challenge",
         "code_challenge_method", "state", "resource")  # fmt: skip
GRANTS = ["authorization_code", "refresh_token"]
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
PAGE = {"X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer"} | NO_STORE
UNKNOWN = "This host does not know the app that sent you here."
LOG = logging.getLogger(__name__)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def redirect_allowed(uri: object) -> bool:
    """https, or http to this same computer, with no fragment and no user."""
    if not isinstance(uri, str) or len(uri) > URI_MOST:
        return False
    try:
        parts = urlsplit(uri)
        parts.port  # noqa: B018 - a port that is not a number raises here
    except ValueError:
        return False
    if "#" in uri or not parts.hostname or not NETLOC.fullmatch(parts.netloc):
        return False
    local = parts.scheme == "http" and parts.hostname in LOCAL
    return parts.scheme == "https" or local


@dataclass(frozen=True)
class Client:
    """A registration is the client id itself, so hostboxd keeps none."""

    id: str
    name: str
    uris: tuple[str, ...]
    host: str | None = None  # where its Client ID Metadata Document is

    @property
    def label(self) -> str:
        at = f" at {self.host}" if self.host and self.name else self.host or ""
        return f"{self.name}{at}"


def client(client_id: str | None) -> Client | None:
    if not client_id or not client_id.startswith("hbc_"):
        return None
    try:
        found = json.loads(unb64(client_id.removeprefix("hbc_")))
        name, uris = found["n"], tuple(found["r"])
    except (ValueError, KeyError, TypeError):
        return None
    if isinstance(name, str) and uris and all(map(redirect_allowed, uris)):
        return Client(client_id, name, uris)
    return None


def tidy(name: str) -> str:
    return " ".join("".join(c for c in name if c.isprintable()).split())


async def known(request: Request, client_id: str | None) -> Client | str:
    """A registration, or an https client id whose document vouches for it."""
    if not (client_id or "").startswith("https://"):
        return client(client_id) or UNKNOWN
    if not cimd.address(client_id):
        return "The app's client id is not an https address with a path."
    host = urlsplit(client_id).hostname
    try:
        doc = await cimd.document(client_id)
    except cimd.Refused as said:
        return f"This host could not read the app's details from {host}: {said}."
    uris, name = doc.get("redirect_uris"), doc.get("client_name") or ""
    if (doc.get("client_id") != client_id or not isinstance(uris, list)
            or not 0 < len(uris) <= MOST_URIS or not all(map(redirect_allowed, uris))
            or not isinstance(name, str) or len(name) > NAME_MOST
            or doc.get("token_endpoint_auth_method", "none") != "none"):
        return (f"The details at {host} must give their own address as client_id, "
                f"1 to {MOST_URIS} redirect_uris, each https or http to loopback, a "
                f"client_name of at most {NAME_MOST} characters, and no secret.")
    return Client(client_id, tidy(name), tuple(uris), host)


@dataclass
class Grant:
    client_id: str
    name: str
    uri: str
    challenge: str
    expires: datetime
    since: float = 0  # the owner token's start when approved
    token_id: str | None = None
    used: bool = False
    replayed: bool = False


def refused(error: str, said: str, status: int = 400) -> Response:
    body = {"error": error, "error_description": said}
    return JSONResponse(body, status, headers=NO_STORE)


def parsed(raw: bytes) -> dict[str, str]:
    try:
        found = parse_qs(raw.decode(errors="replace"), True, max_num_fields=20)
    except ValueError:
        return {}
    return {name: values[0] for name, values in found.items()}


def for_us(request: Request, resource: str | None, needed: bool = False) -> bool:
    """`resource` names this /mcp or its origin: scheme and host in any case, the
    path exactly. /authorize needs it; at /token the code or grant already says."""
    if resource is None:
        return not needed
    try:
        part = urlsplit(resource)
    except ValueError:
        return False
    if part.query or part.fragment or "#" in resource or "?" in resource:
        return False
    named = f"{part.scheme.lower()}://{part.netloc.lower()}{part.path}"
    own = origin(request)
    return named in (own, own + "/", own + MCP)


async def resource_metadata(request: Request) -> Response:
    own = origin(request)
    return JSONResponse({
        "resource": own + MCP, "authorization_servers": [own],
        "bearer_methods_supported": ["header"],
    })  # fmt: skip


async def server_metadata(request: Request) -> Response:
    own = origin(request)
    return JSONResponse({
        "issuer": own, "authorization_endpoint": own + AUTHORIZE,
        "token_endpoint": own + TOKEN, "registration_endpoint": own + REGISTER,
        "response_types_supported": ["code"], "grant_types_supported": GRANTS,
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
        "authorization_response_iss_parameter_supported": True,
        "client_id_metadata_document_supported": True,
    })  # fmt: skip


async def register(request: Request) -> Response:
    try:
        body = json.loads(await request.body())
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return refused("invalid_client_metadata", "send the client's metadata as JSON")
    uris, name = body.get("redirect_uris"), body.get("client_name") or ""
    if not (isinstance(uris, list) and 0 < len(uris) <= MOST_URIS) or not all(
        map(redirect_allowed, uris)
    ):
        said = f"redirect_uris: 1 to {MOST_URIS}, each https or http to loopback"
        return refused("invalid_redirect_uri", f"{said}, with no fragment")
    if not isinstance(name, str) or len(name) > NAME_MOST:
        said = f"client_name is text of at most {NAME_MOST} characters"
        return refused("invalid_client_metadata", said)
    name = tidy(name)
    made = json.dumps({"n": name, "r": uris}, separators=(",", ":"))
    return JSONResponse({
        "client_id": f"hbc_{b64(made.encode())}", "client_id_issued_at": int(time()),
        "client_name": name, "redirect_uris": uris, "grant_types": GRANTS,
        "token_endpoint_auth_method": "none", "response_types": ["code"],
    }, 201, headers=NO_STORE)  # fmt: skip


def shown(body: str, status: int, policy: str) -> Response:
    text = page.T["page"].format(
        name=escape(gethostname()), css=page.CSS, about="", counts="", body=body,
        script="",
    ).replace("<script>\n</script>\n", "")  # fmt: skip
    headers = PAGE | {"Content-Security-Policy": policy}
    return HTMLResponse(text, status, headers=headers)


def stopped(said: str) -> Response:
    """Nothing is sent back to an address hostboxd cannot vouch for."""
    return shown(page.T["stopped"].format(said=escape(said)), 400, page.POLICY)


def back(uri: str, **said: str | None) -> Response:
    query = urlencode({name: value for name, value in said.items() if value})
    parts = urlsplit(uri)  # an empty "?" at the end takes the answer as its query
    joined = f"{parts.query}&{query}" if parts.query else query
    return RedirectResponse(urlunsplit(parts._replace(query=joined)), 303)


async def checked(request: Request, asked: dict) -> Response | tuple[Client, str]:
    found = await known(request, asked.get("client_id"))
    if isinstance(found, str):
        return stopped(found)
    uri = asked.get("redirect_uri") or (found.uris[0] if len(found.uris) == 1 else "")
    if uri not in found.uris:
        said = f"{found.label or 'The app'} asked to send you back to {uri[:100]},"
        where = f"its details at {found.host} list" if found.host else "it registered"
        return stopped(f"{said} which is not an address {where}.")
    iss, state = origin(request), asked.get("state")
    if asked.get("response_type") != "code":
        return back(uri, error="unsupported_response_type", state=state, iss=iss)
    pkce = asked.get("code_challenge_method") == "S256"
    if not (pkce and CHALLENGE.fullmatch(asked.get("code_challenge", ""))):
        said = "PKCE with S256 is required"
        return back(uri, error="invalid_request", error_description=said, state=state,
                    iss=iss)  # fmt: skip
    if not for_us(request, asked.get("resource"), needed=True):
        said = f"resource is required, and this server is {origin(request)}{MCP}"
        return back(uri, error="invalid_target", error_description=said, state=state,
                    iss=iss)  # fmt: skip
    return found, uri


def consent(asked: dict, found: Client, uri: str, wrong=False) -> Response:
    parts, hidden = urlsplit(uri), asked | {"redirect_uri": uri}
    field = '<input type="hidden" name="{}" value="{}">'
    fields = "".join(field.format(k, escape(v)) for k, v in hidden.items())
    port = parts.port or 80
    until = datetime.now(UTC) + timedelta(days=GRANT_DAYS)
    name = found.label or parts.hostname
    who = page.T["chosen" if found.host is None else "read"].format(
        client=escape(name), at=escape(found.host or ""), name=escape(found.name))
    body = page.T["consent"].format(
        host=escape(gethostname()), client=escape(name), who=who,
        back=escape(f"{parts.scheme}://{parts.netloc}"), machines=MACHINES,
        days=GRANT_DAYS, until=f"{until:%Y-%m-%d}", slug=slug(found.name or name),
        local=page.T["local"].format(port=port) if parts.hostname in LOCAL else "",
        fields=fields, said=page.T["wrong"] if wrong else "",
        invalid=' aria-invalid="true"' if wrong else "",
    )  # fmt: skip
    # A browser holds a form's redirect to form-action, so it names where it goes.
    to = f"form-action 'self' {parts.scheme}://{parts.netloc}"
    policy = page.POLICY.replace("form-action 'none'", to)
    policy = policy.replace(" script-src 'unsafe-inline';", "")
    return shown(body, 401 if wrong else 200, policy)


async def authorize(request: Request) -> Response:
    asked = {k: v for k in ASKED if (v := request.query_params.get(k)) is not None}
    found = await checked(request, asked)
    return found if isinstance(found, Response) else consent(asked, *found)


async def decide(request: Request) -> Response:
    """The consent page's form. Approval spends a code from `hostbox pair`, the
    one thing that proves the owner, so a page another site posts approves nothing."""
    form, state = parsed(await request.body()), request.app.state
    now = datetime.now(UTC)
    asked = {name: form[name] for name in ASKED if name in form}
    found = await checked(request, asked)
    if isinstance(found, Response):
        return found
    (approved, uri), iss = found, origin(request)
    if form.get("decision") != "approve":
        return back(uri, error="access_denied", state=asked.get("state"), iss=iss)
    if not state.pairing.redeem(form.get("pairing", ""), now):
        return consent(asked, approved, uri, wrong=True)
    forgotten = now - timedelta(seconds=KEPT_SECONDS)
    for spent in [k for k, g in state.grants.items() if g.expires < forgotten]:
        del state.grants[spent]
    code = secrets.token_urlsafe(32)
    owner_token(state)  # a rotation since the page was drawn takes hold first
    state.grants[hashed(code)] = Grant(
        approved.id, approved.name or approved.label, uri, asked["code_challenge"],
        now + timedelta(seconds=CODE_SECONDS), getattr(state, "owner_since", 0),
    )  # fmt: skip
    LOG.info("%s: the owner approved a sign-in by %r", request.state.id, approved.label)
    return back(uri, code=code, state=asked.get("state"), iss=iss)


def slug(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", name.lower())
    return "-".join(words)[:20].strip("-") or "client"


def issued(key: str, token_id: str, value: str, client_id: str, until: datetime):
    data = {"t": token_id, "h": hashed(value)[:32], "c": hashed(client_id)[:16],
            "u": int(until.timestamp())}  # fmt: skip
    text = b64(json.dumps(data, separators=(",", ":")).encode())
    left = min(ACCESS_SECONDS, int(until.timestamp() - time()))
    return JSONResponse({
        "access_token": value, "token_type": "Bearer", "expires_in": left,
        "refresh_token": f"hbr_{text}.{sealed(key, text)}",
    }, headers=NO_STORE)  # fmt: skip


def sealed(key: str, text: str) -> str:
    """Signed with the owner token, so rotate-owner ends every refresh."""
    said = hmac.new(key.encode(), f"hostbox refresh {text}".encode(), "sha256")
    return b64(said.digest())


def opened(key: str, value: str) -> dict | None:
    text, _, said = value.removeprefix("hbr_").rpartition(".")
    if not value.startswith("hbr_") or not compare_digest(
        said.encode(), sealed(key, text).encode()
    ):
        return None
    return json.loads(unb64(text))


async def exchange(request: Request, form: dict[str, str]) -> Response:
    state, now = request.app.state, datetime.now(UTC)
    grant = state.grants.get(hashed(form.get("code", "")))
    if grant is None or grant.used:
        if made := grant and grant.token_id:
            await state.store.write(lambda tx: tx.revoke_token(made, now))
        elif grant:  # the first trade is still minting: it revokes what it makes
            grant.replayed = True
        return refused("invalid_grant", "this code is spent or unknown; sign in again")
    grant.used, verifier = True, form.get("code_verifier", "")
    digest = b64(hashlib.sha256(verifier.encode()).digest())
    if not (PKCE.fullmatch(verifier) and compare_digest(digest, grant.challenge)):
        return refused("invalid_grant", "code_verifier does not match the challenge")
    if now >= grant.expires or form.get("client_id") != grant.client_id:
        return refused("invalid_grant", "this code has ended or is another client's")
    if form.get("redirect_uri", grant.uri) != grant.uri:
        return refused("invalid_grant", "redirect_uri is not the one this code was for")
    key = owner_token(state)
    if grant.since != getattr(state, "owner_since", 0):
        return refused("invalid_grant", "the owner token changed since this approval")
    if not for_us(request, form.get("resource")):
        return refused("invalid_target", f"this server is {origin(request)}{MCP}")
    name = f"oauth-{slug(grant.name)}-{ulid()[-6:]}"
    asked = wire.NewToken(name=name, maxMachines=MACHINES, expiresInDays=None)
    ends = now + timedelta(seconds=ACCESS_SECONDS)
    token, value = await state.store.write(lambda tx: mint(tx, asked, now, until=ends))
    grant.token_id = token.id
    if grant.replayed or owner_token(state) != key:
        await state.store.write(lambda tx: tx.revoke_token(token.id, now))
        return refused("invalid_grant", "this code was traded twice, or the owner "
                       "token changed during the trade; sign in again")  # fmt: skip
    until = now + timedelta(days=GRANT_DAYS)
    return issued(key, token.id, value, grant.client_id, until)


async def refresh(request: Request, form: dict[str, str]) -> Response:
    """A refresh gives the token a new value and an hour more, until the grant's
    days end. A refresh token used twice was copied, so it ends the sign-in."""
    state, now = request.app.state, datetime.now(UTC)
    key = owner_token(state)
    data = opened(key, form.get("refresh_token", ""))
    if data is None or data["c"] != hashed(form.get("client_id", ""))[:16]:
        said = "this host gave that client no such refresh token"
        return refused("invalid_grant", said)
    if not for_us(request, form.get("resource")):
        return refused("invalid_target", f"this server is {origin(request)}{MCP}")
    until = datetime.fromtimestamp(data["u"], UTC)
    value = f"hba_{secrets.token_urlsafe(32)}"

    def step(tx) -> str | None:
        token = tx.token_by_ref(data["t"])
        if token is None or token.revoked or now >= until:
            return "this sign-in has ended; sign in again"
        if token.sha256[:32] != data["h"]:
            tx.revoke_token(token.id, now)
            LOG.warning("a refresh token of %s was used twice; it is revoked", token.id)
            return "this refresh token was used before, so its sign-in is revoked"
        ends = min(now + timedelta(seconds=ACCESS_SECONDS), until)
        tx.reissue_token(token.id, hashed(value), ends)
        return None

    if said := await state.store.write(step):
        return refused("invalid_grant", said)
    if owner_token(state) != key:  # rotated during the write: the sign-in ends
        await state.store.write(lambda tx: tx.revoke_token(data["t"], now))
        return refused("invalid_grant", "the owner token changed; sign in again")
    return issued(key, data["t"], value, form["client_id"], until)


async def token(request: Request) -> Response:
    form = parsed(await request.body())
    if form.get("grant_type") == "authorization_code":
        return await exchange(request, form)
    if form.get("grant_type") == "refresh_token":
        return await refresh(request, form)
    said = "grant_type is authorization_code or refresh_token"
    return refused("unsupported_grant_type", said)


OAUTH = (
    ("GET", RESOURCE, resource_metadata), ("GET", RESOURCE + MCP, resource_metadata),
    ("GET", SERVER, server_metadata), ("POST", REGISTER, register),
    ("GET", AUTHORIZE, authorize), ("POST", AUTHORIZE, decide), ("POST", TOKEN, token),
)  # fmt: skip
