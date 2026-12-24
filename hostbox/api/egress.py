"""Report outbound requests and refusals for one machine."""

import asyncio
import logging
from datetime import UTC, datetime
from functools import partial

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api.lookup import find
from hostbox.api.wire import stamp
from hostbox.domain import types as t
from hostbox.egress.proxy import LOG_MOST
from hostbox.runtime.base import RuntimeUnavailable

at = partial(datetime.fromtimestamp, tz=UTC)

NO_NETWORK = "this machine's egress is none, so it has no network to log"
NO_ENTRY = "the egress proxy holds no log of a machine that is not running"
OLDER = "the egress proxy is older than hostboxd: no log until hostboxd replaces it"


async def machine_egress(request: Request, id: str) -> Response:
    state, said, reason = request.app.state, None, NO_NETWORK
    with state.store.read() as tx:
        machine = find(tx, id)
    try:
        if machine.egress_mode is t.EgressMode.ALLOWLIST:
            said = await state.runtime.egress_log(machine.id)
            reason = OLDER if said is None else NO_ENTRY
    except RuntimeUnavailable as error:
        reason = f"the egress proxy did not answer: {error}"
    if said is None or said["since"] is None:
        empty = {"connections": [], "kept": LOG_MOST, "since": None}
        return JSONResponse(empty | {"reason": reason})
    rows = [{**row, "at": stamp(at(row["at"]))} for row in said["connections"]]
    shown = {"connections": rows, "kept": said["kept"], "reason": None}
    return JSONResponse(shown | {"since": stamp(at(said["since"]))})


REFUSED_READ_SECONDS = 2


async def refused_since(runtime, machine: t.Machine, began: datetime) -> list[str]:
    """The hosts the proxy refused this machine since began, oldest first; a log
    that cannot be read in time names none."""
    after = began.timestamp() - 0.001  # the proxy keeps milliseconds
    try:
        reading = runtime.egress_log(machine.id)
        said = await asyncio.wait_for(reading, REFUSED_READ_SECONDS)
        rows = (said or {}).get("connections") or ()
        named = [f"{r['host']}:{r['port']}" for r in reversed(rows)
                 if r["result"] == "refused" and r["at"] >= after]  # fmt: skip
    except Exception as error:  # a failed read never fails the exec
        logging.info("egress log after an exec: %r", error)
        return []
    return list(dict.fromkeys(named))
