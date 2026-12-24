"""Exchange short-lived pairing codes for access to a host."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from secrets import choice
from threading import Lock

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.errors import ApiError
from hostbox.api.lookup import CROCKFORD, ulid
from hostbox.api.tokens import mint
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.types import TokenScope

ALPHABET = CROCKFORD.upper()
LOOKALIKES = str.maketrans("OIL", "011", "- \n\r\t")
LIFETIME_SECONDS = 600
WRONG_CODES_ALLOWED = 5


def digest(code: str) -> bytes:
    typed = code.upper().translate(LOOKALIKES)
    return sha256(typed.encode(errors="replace")).digest()


@dataclass
class Live:
    digest: bytes
    expires_at: datetime
    wrong: int = 0


class Pairing:
    def __init__(self) -> None:
        self.live: Live | None = None
        self.turn = Lock()

    def make(self, now: datetime) -> tuple[str, datetime]:
        drawn = "".join(choice(ALPHABET) for _ in range(8))
        expires_at = now + timedelta(seconds=LIFETIME_SECONDS)
        with self.turn:
            self.live = Live(digest(drawn), expires_at)
        return f"{drawn[:4]}-{drawn[4:]}", expires_at

    def void(self) -> None:
        with self.turn:
            self.live = None

    def redeem(self, code: str, now: datetime) -> bool:
        with self.turn:
            live = self.live
            if live is None or now >= live.expires_at:
                self.live = None
                return False
            if compare_digest(digest(code), live.digest):
                self.live = None
                return True
            live.wrong += 1
            if live.wrong >= WRONG_CODES_ALLOWED:
                self.live = None
            return False


async def make_code(request: Request) -> Response:
    code, expires_at = request.app.state.pairing.make(datetime.now(UTC))
    return JSONResponse({"code": code, "expiresAt": wire.stamp(expires_at)})


async def pair(request: Request) -> Response:
    body, state = wire.Pair.parse(await request.body()), request.app.state
    now = datetime.now(UTC)
    if not state.pairing.redeem(body.code, now):
        raise ApiError(Http.INVALID_TICKET, "this code does not work; make a new one")
    scope = TokenScope.OWN if body.machineId is None else TokenScope.MACHINE
    asked = wire.NewToken(
        name=f"paired-{ulid()[-10:]}", scope=scope, machineId=body.machineId
    )
    _, value = await state.store.write(lambda tx: mint(tx, asked, now))
    host = wire.host(state)
    return JSONResponse({
        "token": value, "installId": host["installId"], "hostname": host["hostname"],
    })  # fmt: skip
