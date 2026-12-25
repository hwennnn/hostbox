"""The trail of what each token did."""

import re
from dataclasses import asdict
from datetime import UTC, datetime
from itertools import islice

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from pydantic import AwareDatetime, Field
from starlette.routing import Match

from hostbox.api import wire
from hostbox.api.auth import CALLER, MCP
from hostbox.api.lookup import FOUND
from hostbox.domain import types as t

READS = ("GET", "HEAD")
NAME_MOST = 63  # a machine's or a token's name at its longest; an id is shorter
METHOD_MOST = 16


class AuditPage(wire.Page):
    token: str | None = Field(None, max_length=128)
    since: AwareDatetime | None = None
    until: AwareDatetime | None = None
    cursor: str | None = Field(None, pattern=r"^\d{1,18}$")


def matched(request: Request) -> tuple[str, dict]:
    """The route's pattern and parameters, also for one refused before routing."""
    if route := request.scope.get("route"):
        return route.path, request.scope.get("path_params", {})
    for route in request.app.routes:
        match, child = route.matches(request.scope)
        if match is Match.FULL:
            return route.path, child.get("path_params", {})
    return "?", {}


def note(request: Request, status: int, code: str | None, by=None) -> None:
    """A request by a token with an id that wrote or was refused. Never a body but
    an exec's command line, as `execs` keeps it, and never a header or a query. A
    batch's calls name by, the token that sent it, when they run as the owner."""
    token = by or CALLER.get(None)
    if token is None or request.url.path == MCP:
        return
    if request.method in READS and status < 400:
        return
    path, params = matched(request)
    machine = (FOUND.get() or {}).get("machine")
    if machine is None and path.startswith("/v1/machines/{id}"):
        machine = params.get("id", "")[:NAME_MOST]  # as given: it named none
    method, name = request.method[:METHOD_MOST], token.name[:NAME_MOST]
    request.app.state.store.note(t.Audit(
        seq=None, at=datetime.now(UTC), token_id=token.id, token_name=name,
        scope=token.scope, call=f"{method} {path}", machine_id=machine,
        status=status, code=code or getattr(request.state, "code", None),
        command=getattr(request.state, "command", None),
    ))  # fmt: skip


def entry(row: t.Audit) -> dict:
    said = {re.sub("_(.)", lambda m: m[1].upper(), k): v
            for k, v in asdict(row).items()}
    return said | {"at": wire.stamp(row.at)}


async def list_audit(request: Request) -> Response:
    """Newest first, the entries held unwritten and then the rows committed: a read
    makes no commit and waits for none."""
    asked, store = wire.query(request, AuditPage), request.app.state.store
    caller, before = CALLER.get(), asked.cursor and int(asked.cursor)
    agents_only = bool(caller and caller.scope is t.TokenScope.ALL)

    def wanted(row: t.Audit) -> bool:
        return (
            asked.token in (None, row.token_id, row.token_name)
            and (asked.since is None or asked.since <= row.at)
            and (asked.until is None or row.at < asked.until)
            and (before is None or row.seq < before)
            and not (agents_only and row.scope is t.TokenScope.OWNER)
        )

    with store.read() as tx:
        rows = tx.audit_page(
            asked.token, asked.since, asked.until, before, asked.limit + 1, agents_only
        )
        held = list(islice(filter(wanted, store.held(tx)), asked.limit + 1))
    more, rows = len(held + rows) > asked.limit, (held + rows)[: asked.limit]
    cursor = str(rows[-1].seq) if more else None
    return JSONResponse({"entries": [entry(r) for r in rows], "nextCursor": cursor})
