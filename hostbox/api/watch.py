"""Expose pool capacity, metrics and machine activity."""

import asyncio
import json
import re
from collections import Counter
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import NamedTuple

from fastapi import Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST

from hostbox.api.auth import CALLER, reads
from hostbox.api.errors import ApiError
from hostbox.api.lookup import find
from hostbox.api.wire import stamp
from hostbox.domain import lifecycle
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.invariants import in_rows
from hostbox.domain.types import MachineState as S
from hostbox.engine.sampler import Sample
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.store.store import Store

MOST_SINCE = timedelta(hours=24)
UNITS = {"s": "seconds", "m": "minutes", "h": "hours"}
POLL_SECONDS = 0.05
PING_SECONDS = 1
BATCH = 100
ORPHAN_WINDOW = timedelta(hours=24)
COUNTED = (S.RUNNING, S.STARTING, S.STOPPED, S.SUSPENDED, S.ERROR)


class Seen(NamedTuple):
    now: datetime
    machines: list[t.Machine]
    slots: list[t.Slot]
    queue: list[t.Operation]
    lost: int
    violations: Counter[str]


def held_gib(state, tx) -> int:
    """The disk every live machine and kept snapshot holds, whoever's, as a create
    admits against the budget."""
    held = sum(m.disk_gib for m in tx.live_machines())
    freed = state.reconciler.freed
    return held + sum(s.disk_gib for s in tx.snapshots() if s.id not in freed)


def seen(state) -> Seen:
    now = state.now()
    with state.store.read() as tx:
        machines, slots = tx.live_machines(), tx.slots()
        active = {
            o.machine_id for o in tx.active_operations()
            if o.type not in lifecycle.HOLD_STILL
        }  # fmt: skip
        named = active | {slot.machine_id for slot in slots}
        unread = named - {m.id for m in machines}
        rows = [tx.machine(id) for id in sorted(unread)]
        machines += [m for m in rows if m and m.state is S.DELETED]
        queue = [w.operation for w in tx.wanting(0, tx.count_wanting(), joined=True)]
        lost = tx.count_events("orphan_instance", now - ORPHAN_WINDOW)
    rows = in_rows(machines, slots, active, state.host.budget)
    return Seen(now, machines, slots, queue, lost, rows + state.reconciler.violations)


def pool(state, pages: tuple = (None, {})) -> dict[str, object]:
    budget, reconciler = state.host.budget, state.reconciler
    now, machines, slots, queue, lost, violations = seen(state)
    wants = Counter(op.priority for op in queue)
    oldest = min((op.enqueued_at for op in queue), default=now)
    states = Counter(S.STARTING if m.state is S.CREATING else m.state for m in machines)
    with state.store.read() as tx:
        held = held_gib(state, tx)
    return {
        "slots": {
            "held": len(slots), "maxInstances": budget.max_instances,
            "memReservedMiB": sum(slot.mem_mib for slot in slots),
            "memBudgetMiB": budget.mem_budget_mib,
            "vcpusReserved": sum(slot.vcpus for slot in slots),
            "vcpuBudget": budget.vcpu_budget,
        },
        "queue": {
            "interactive": wants[t.Priority.INTERACTIVE],
            "batch": wants[t.Priority.BATCH],
            "oldestWaitSeconds": int((now - oldest).total_seconds()),
        },
        "machines": {state: states[state] for state in COUNTED},
        "orphans": {"instances24h": lost, **reconciler.orphans},
        "invariantViolations": violations.total(),
        "holdersPutBack": getattr(state.runtime, "put_back", 0),
        "prunesSeen": getattr(state.runtime, "prunes", 0),
        "outsidePool": outside_pool(state),
        "olderHolders": older_holders(state),
        "oldAgents": old_agents(state, machines),
        "hugePages": huge_pages(machines, *pages),
        "disk": {
            "usedGiB": round(reconciler.disk_use_bytes / 2**30, 1), "heldGiB": held,
            "templatesGiB": round(reconciler.template_bytes / 2**30, 1),
            "budgetGiB": state.host.disk_budget_gib,
            "measuredAt": stamp(reconciler.measured_at),
        },
        "draining": state.converger.draining,
        "lastReconcileAt": stamp(reconciler.ticked_at),
        "lastLoadRun": None,
    }  # fmt: skip


def outside_pool(state) -> dict[str, object]:
    """Ready snapshots the last listing found outside the pool. A failed one is
    listed to a caller that reads it, and its host paths and volumes to the owner."""
    unpooled, unmoved = state.reconciler.unpooled, state.reconciler.unmoved
    outside, caller = [], CALLER.get(None)
    if unpooled:
        with state.store.read() as tx:
            outside = [s for s in tx.snapshots() if s.id in unpooled
                       and s.state is t.SnapshotState.READY]  # fmt: skip
    owner = caller is None or caller.scope is t.TokenScope.OWNER
    failed = [
        {"id": s.id, "name": s.name, "reasonCode": unmoved[s.id][2],
         **({"reason": unmoved[s.id][1]} if owner else {}),
         "nextTryAt": stamp(unmoved[s.id][0])}
        for s in sorted(outside, key=lambda s: s.id)
        if s.id in unmoved and reads(caller, s)
    ]  # fmt: skip
    return {"snapshots": len(outside), "failed": failed}


def older_holders(state) -> dict[str, object]:
    """Version holders that name no install, from the holders' last pass. Their
    names are the engine's, so only the owner reads them."""
    names, caller = getattr(state.runtime, "older_holders", []), CALLER.get(None)
    owner = caller is None or caller.scope is t.TokenScope.OWNER
    return {"count": len(names), **({"names": list(names)} if owner else {})}


def old_agents(state, machines: list[t.Machine]) -> dict[str, object]:
    """Machines whose guest agent closed on a frame of this release, counted for
    every caller and named to one that reads them."""
    # A copy: a delete on a worker thread takes an entry out between two looks.
    lacking, caller = dict(getattr(state.runtime, "old_agents", {})), CALLER.get(None)
    old = [m for m in machines if m.instance_id in lacking]
    old.sort(key=lambda m: m.name)
    named = [
        {"id": m.id, "name": m.name, "lacks": list(lacking[m.instance_id])}
        for m in old if reads(caller, m)
    ]  # fmt: skip
    return {"count": len(old), "machines": named}


def huge_pages(machines: list[t.Machine], host, backed: dict) -> dict[str, object]:
    """The host's mode for every caller, each running machine's pages for the owner."""
    caller = CALLER.get(None)
    if caller is not None and caller.scope is not t.TokenScope.OWNER:
        return {"host": host}
    named = [
        {"id": m.id, "name": m.name, "hugeMiB": backed[m.instance_id][0] // 2**20,
         "rssMiB": backed[m.instance_id][1] // 2**20}
        for m in sorted(machines, key=lambda m: m.name) if m.instance_id in backed
    ]  # fmt: skip
    return {"host": host, "machines": named}


async def get_pool(request: Request) -> Response:
    read = getattr(request.app.state.runtime, "huge_pages", None)
    pages = await asyncio.to_thread(read) if read else (None, {})
    return JSONResponse(pool(request.app.state, pages))


async def get_metrics(request: Request) -> Response:
    state = request.app.state
    _, machines, slots, queue, _, violations = seen(state)
    try:
        egress = await state.runtime.egress_counts()
    except RuntimeUnavailable:
        egress = {}
    state.metrics.audit_lost.seen = state.store.lost
    text = state.metrics.publish(
        machines, slots, queue, state.host.budget,
        state.reconciler.orphans["disks"], violations, egress,
    )  # fmt: skip
    return Response(text, media_type=CONTENT_TYPE_LATEST)


def window(request: Request) -> timedelta:
    given = request.query_params.get("since", "1h")
    found = re.fullmatch("([0-9]{1,6})([smh])", given)
    span = found and timedelta(**{UNITS[found[2]]: int(found[1])})
    if not span or span > MOST_SINCE:
        raise ApiError(Http.BAD_REQUEST, "since must be like 30m or 2h, at most 24h")
    return span


def sample(kept: Sample) -> dict[str, object]:
    stats = kept.stats
    return {
        "at": stamp(kept.at), "memBytes": stats.mem_bytes,
        "memLimitBytes": stats.mem_limit_bytes, "cpuSeconds": stats.cpu_seconds,
        "pids": stats.pids, "diskUsedBytes": stats.disk_used_bytes,
    }  # fmt: skip


async def machine_metrics(request: Request, id: str) -> Response:
    state, span = request.app.state, window(request)
    with state.store.read() as tx:
        machine = find(tx, id)
    kept = state.sampler.samples.get(machine.id, ())
    since = datetime.now(UTC) - span
    found = [sample(one) for one in kept if one.at >= since]
    return JSONResponse({"samples": found})


def frame(row: t.Event) -> str:
    data = {
        "seq": row.seq, "at": stamp(row.at), "kind": row.kind,
        "machineId": row.machine_id, "operationId": row.operation_id, "data": row.data,
    }  # fmt: skip
    return f"id: {row.seq}\nevent: {row.kind}\ndata: {json.dumps(data)}\n\n"


async def feed(
    store: Store, seq: int, machine: str | None, caller: t.Token | None = None
) -> AsyncIterator[str]:
    yield f"id: {seq}\n\n"
    pinged = 0.0
    while True:
        with store.read() as tx:
            if caller and not tx.token_live(caller.id, datetime.now(UTC)):
                return
            rows = tx.events_after(seq, BATCH)
            shown = {
                row.seq for row in rows
                if reads(caller, row, tx.machine(row.machine_id))
            }  # fmt: skip
        for row in rows:
            seq = row.seq
            if row.seq in shown and machine in (None, row.machine_id):
                yield frame(row)
        if rows or monotonic() - pinged >= PING_SECONDS:
            pinged = monotonic()
            yield f"id: {seq}\n\n: ping\n\n"
        await asyncio.sleep(0 if len(rows) == BATCH else POLL_SECONDS)


def resumed(request: Request) -> int | None:
    given = request.headers.get("last-event-id")
    if given is None:
        return None
    if not re.fullmatch("[0-9]{1,18}", given):
        raise ApiError(Http.BAD_REQUEST, "Last-Event-ID must be an event's seq")
    return int(given)


async def stream_events(request: Request) -> Response:
    store, seq = request.app.state.store, resumed(request)
    ref = request.query_params.get("machineId")
    with store.read() as tx:
        machine = find(tx, ref).id if ref else None
        start = tx.last_event() if seq is None else max(seq, tx.first_event() - 1)
    events = feed(store, start, machine, CALLER.get())
    return StreamingResponse(events, media_type="text/event-stream")
