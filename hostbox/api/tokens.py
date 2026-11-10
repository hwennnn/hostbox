import hashlib
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.errors import ApiError
from hostbox.api.lookup import find, ulid
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.lifecycle import withdraw
from hostbox.engine.reaper import Plan

LISTED_AFTER_REVOKE = timedelta(days=7)
S = t.MachineState
ON_THE_WAY_UP = (S.CREATING, S.STARTING, S.RESUMING)


def shown(tx, token: t.Token) -> dict[str, object]:
    return wire.token(token, tx.count_machines_of(token.id))


def mint(tx, body: wire.NewToken, now: datetime) -> tuple[t.Token, str]:
    value = f"hba_{secrets.token_urlsafe(32)}"
    days, machine = body.expiresInDays, body.machineId
    held = tx.token_by_ref(body.name)
    if held and tx.token_live(held.id, now):
        raise ApiError(Http.NAME_TAKEN, f"a live token is named {body.name}")
    token = t.Token(
        id=t.TokenId(f"tok_{ulid()}"), name=body.name, scope=body.scope,
        machine_id=machine and find(tx, machine).id, max_machines=body.maxMachines,
        sha256=hashlib.sha256(value.encode()).hexdigest(), created=now,
        expires=days and now + timedelta(days=days), last_used=None, revoked=None,
    )  # fmt: skip
    tx.insert_token(token)
    return token, value


async def create_token(request: Request) -> Response:
    body, now = wire.NewToken.parse(await request.body()), datetime.now(UTC)
    with request.app.state.store.transaction() as tx:
        token, value = mint(tx, body, now)
        return JSONResponse(shown(tx, token) | {"token": value}, 201)


def listed(tx, now: datetime) -> list[dict[str, object]]:
    return [shown(tx, x) for x in tx.tokens(now - LISTED_AFTER_REVOKE)]


async def list_tokens(request: Request) -> Response:
    with request.app.state.store.transaction() as tx:
        return JSONResponse({"tokens": listed(tx, datetime.now(UTC))})


async def revoke_token(request: Request, id: str) -> Response:
    stop = wire.Revoke.parse(await request.body()).stopMachines
    state, now, withdrawn = request.app.state, datetime.now(UTC), []
    with state.store.transaction() as tx:
        token = tx.token_by_ref(id)
        if token is None:
            raise ApiError(Http.NOT_FOUND, f"no token {id}")
        tx.revoke_token(token.id, now)
        token = tx.token_by_ref(token.id)
        made = [m for m in tx.live_machines() if m.token_id == token.id] if stop else []
        for machine in made:
            op_id = t.OperationId(f"op_{ulid()}")
            if rest := withdraw(machine, operation_id=op_id, now=now):
                tx.submit(machine, *rest, replaces=True)
                withdrawn.append(machine.id)
            elif machine.state in ON_THE_WAY_UP:
                tx.write_machine(replace(machine, desired_state=t.DesiredState.STOPPED))
        answer = shown(tx, token)
    for machine_id in withdrawn:
        state.converger.kick(machine_id)
    stops = [Plan(m, t.OperationType.STOP, t.OperationTrigger.API) for m in made]
    state.reaper.act(stops)
    return JSONResponse(answer)
