"""Issue, list and revoke API credentials."""

import hashlib
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.auth import CALLER, acted, by_the_owner_token
from hostbox.api.errors import ApiError
from hostbox.api.lookup import find, ulid
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.lifecycle import withdraw
from hostbox.engine.reaper import Plan

LISTED_AFTER_REVOKE = timedelta(days=7)
S = t.MachineState
ON_THE_WAY_UP = (S.CREATING, S.STARTING, S.RESUMING)
OWNER = t.TokenScope.OWNER


def shown(tx, token: t.Token) -> dict[str, object]:
    return wire.token(token, tx.count_machines_of(token.id))


def mint(
    tx, body: wire.NewToken, now: datetime, made_by: t.TokenId | None = None,
    until: datetime | None = None,
) -> tuple[t.Token, str]:
    value = f"hba_{secrets.token_urlsafe(32)}"
    days, machine = body.expiresInDays, body.machineId
    held = tx.token_by_ref(body.name)
    if held and tx.token_live(held.id, now):
        raise ApiError(Http.NAME_TAKEN, f"a live token is named {body.name}")
    token = t.Token(
        id=t.TokenId(f"tok_{ulid()}"), name=body.name, scope=body.scope,
        machine_id=machine and find(tx, machine).id, max_machines=body.maxMachines,
        sha256=hashlib.sha256(value.encode()).hexdigest(), created=now,
        expires=until or days and now + timedelta(days=days), last_used=None,
        revoked=None, made_by=made_by,
    )  # fmt: skip
    tx.insert_token(token)
    return token, value


async def create_token(request: Request) -> Response:
    body, now = wire.NewToken.parse(await request.body()), datetime.now(UTC)
    if body.scope is OWNER and not by_the_owner_token(request):
        said = "only the owner token, sent as a bearer token, makes one of scope owner"
        raise ApiError(Http.PERMISSION_DENIED, said)
    caller = CALLER.get()
    made_by = caller.id if caller and caller.scope is OWNER else None

    def step(tx) -> dict[str, object]:
        token, value = mint(tx, body, now, made_by)
        return shown(tx, token) | {"token": value}

    return JSONResponse(await acted(request.app.state.store, step), 201)


def listed(tx, now: datetime) -> list[dict[str, object]]:
    return [shown(tx, x) for x in tx.tokens(now - LISTED_AFTER_REVOKE)]


def maker(tx, ref: str) -> t.Token:
    """The id is the key: a name names a maker only while one token ever had it."""
    found = tx.tokens_named(ref)
    exact = [x for x in found if x.id == ref]
    if len(found) > 1 and not exact:
        ids = ", ".join(x.id for x in found)
        said = f"{len(found)} tokens have had the name {ref}: {ids}; name one by id"
        raise ApiError(Http.BAD_REQUEST, said)
    if not found:
        raise ApiError(Http.NOT_FOUND, f"no token {ref}")
    return (exact or found)[0]


async def list_tokens(request: Request) -> Response:
    ref, now = wire.query(request, wire.MadeBy).madeBy, datetime.now(UTC)
    with request.app.state.store.read() as tx:
        if ref is None:
            return JSONResponse({"tokens": listed(tx, now)})
        by = maker(tx, ref)
        made = [x for x in tx.tokens(now - LISTED_AFTER_REVOKE) if x.made_by == by.id]
        made = [shown(tx, x) for x in made]
        return JSONResponse({"tokens": made, "maker": shown(tx, by)})


async def revoke_token(request: Request, id: str) -> Response:
    stop = wire.Revoke.parse(await request.body()).stopMachines
    state, now = request.app.state, datetime.now(UTC)

    def step(tx) -> tuple[list[t.MachineId], list[Plan], dict[str, object]]:
        token = tx.token_by_ref(id)
        if token is None:
            raise ApiError(Http.NOT_FOUND, f"no token {id}")
        if (caller := CALLER.get()) and token.scope is OWNER is caller.scope:
            if token.id != caller.id:
                said = "an owner credential ends itself, and no other one"
                raise ApiError(Http.PERMISSION_DENIED, said)
        tx.revoke_token(token.id, now)
        token = tx.token_by_ref(token.id)
        made = [m for m in tx.live_machines() if m.token_id == token.id] if stop else []
        moved, stopped = [], []
        for machine in made:
            op_id = t.OperationId(f"op_{ulid()}")
            plan = Plan(machine, t.OperationType.STOP, t.OperationTrigger.API)
            if rest := withdraw(machine, operation_id=op_id, now=now):
                tx.submit(machine, *rest, replaces=True)
                moved.append(machine.id)
            elif machine.state in ON_THE_WAY_UP:
                tx.write_machine(replace(machine, desired_state=t.DesiredState.STOPPED))
            elif (asked := state.reaper.asked(plan)) and tx.submit(machine, *asked):
                stopped.append(plan)
        return moved, stopped, shown(tx, token)

    def ended(done: tuple[list[t.MachineId], list[Plan], dict[str, object]]) -> None:
        for machine_id in done[0]:
            state.converger.kick(machine_id)
        for plan in done[1]:
            state.reaper.acted(plan, True)

    *_, answer = await acted(state.store, step, ended)
    return JSONResponse(answer)
