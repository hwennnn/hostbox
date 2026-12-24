"""Manage named secrets without returning stored values to callers."""

import re
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, Field

from hostbox.api import wire
from hostbox.api.auth import acted
from hostbox.api.errors import ApiError
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http

NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"


def one_line(text: str) -> str:
    if not all(c == "\t" or " " <= c <= "~" for c in text):
        raise ValueError("must be printable ASCII on one line, as a header holds it")
    return text


def holds_value(text: str) -> str:
    if "{value}" not in text:
        raise ValueError("must hold {value}")
    return text


Host = Annotated[str, Field(max_length=253, pattern=rf"^{LABEL}(\.{LABEL})*$")]


class NewSecret(wire.Body):
    value: Annotated[str, Field(min_length=1), AfterValidator(one_line)]
    delivery: Literal["proxy", "env"] = "proxy"
    hosts: list[Host] = Field(min_length=1, max_length=32)
    header: Annotated[str, Field(pattern=r"^[A-Za-z0-9-]{1,64}$")] = "Authorization"
    format: Annotated[str, AfterValidator(one_line), AfterValidator(holds_value)] = (
        "Bearer {value}"
    )


def shown(secret: t.Secret) -> dict[str, object]:
    return {
        "name": secret.name, "delivery": secret.delivery, "hosts": list(secret.hosts),
        "header": secret.header, "version": secret.version,
        "updatedAt": wire.stamp(secret.updated),
    }  # fmt: skip


def named(name: str) -> str:
    if not NAME.fullmatch(name):
        said = "name: 1 to 128 of A-Za-z0-9_, not a digit first"
        raise ApiError(Http.BAD_REQUEST, said)
    return name


async def put_secret(request: Request, name: str) -> Response:
    name, body = named(name), NewSecret.parse(await request.body())
    if body.delivery == "env":
        said = "delivery env is reserved for later: no real value enters a guest"
        raise ApiError(Http.FEATURE_DISABLED, said)

    def step(tx) -> tuple[t.Secret | None, t.Secret]:
        held = tx.secret(name)
        secret = t.Secret(
            name=name, value=body.value, delivery=body.delivery,
            hosts=tuple(body.hosts), header=body.header, format=body.format,
            version=held.version + 1 if held else 1, updated=datetime.now(UTC),
        )  # fmt: skip
        tx.put_secret(secret)
        return held, secret

    held, secret = await acted(request.app.state.store, step)
    return JSONResponse(shown(secret), 200 if held else 201)


async def list_secrets(request: Request) -> Response:
    with request.app.state.store.read() as tx:
        return JSONResponse({"secrets": [shown(x) for x in tx.secrets()]})


async def delete_secret(request: Request, name: str) -> Response:

    def step(tx) -> None:
        if not tx.delete_secret(name):
            raise ApiError(Http.NOT_FOUND, f"no secret {name}")

    await acted(request.app.state.store, step)
    return JSONResponse({"deleted": True})
