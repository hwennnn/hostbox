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
from hostbox.api.lookup import CROCKFORD
from hostbox.domain.errors import HttpErrorCode as Http

ALPHABET = CROCKFORD.upper()
LOOKALIKES = str.maketrans("OIL", "011", "- \n\r\t")
LIFETIME_SECONDS = 600
WRONG_CODES_ALLOWED = 5
MAX_BODY_BYTES = 1024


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


async def small_body(request: Request) -> bytes:
    raw = b""
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_BODY_BYTES:
            raise ApiError(Http.TOO_LARGE, "a pairing request is one short code")
    return raw


async def pair(request: Request) -> Response:
    body, state = wire.Pair.parse(await small_body(request)), request.app.state
    if not state.pairing.redeem(body.code, datetime.now(UTC)):
        raise ApiError(Http.INVALID_TICKET, "this code does not work; make a new one")
    host = wire.host(state)
    return JSONResponse({
        "token": state.token, "installId": host["installId"],
        "hostname": host["hostname"],
    })  # fmt: skip
