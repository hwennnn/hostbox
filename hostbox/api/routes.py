import asyncio
import json
import secrets
from collections.abc import Awaitable
from contextlib import suppress
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.metadata import version
from time import monotonic

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.auth import (
    acting,
    caller_id,
    owned_by,
    refuse_an_ended_caller,
    refuse_beyond_a_machine,
    refuse_past_limit,
    refuse_to_act,
    sees,
)
from hostbox.api.errors import ApiError
from hostbox.api.exec import exec_machine
from hostbox.api.files import get_files, put_file, read_content
from hostbox.api.host import Host
from hostbox.api.lookup import find, find_snapshot, ulid
from hostbox.api.pair import make_code, pair
from hostbox.api.tokens import create_token, list_tokens, revoke_token
from hostbox.api.watch import (
    get_metrics,
    get_pool,
    machine_metrics,
    stream_events,
)
from hostbox.domain import lifecycle
from hostbox.domain import types as t
from hostbox.domain.admission import Waiting, admit, fits_an_empty_pool
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as Kind
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.store.store import fingerprint

WAIT_POLL_SECONDS = 0.05
NO_CAPACITY_RETRY_SECONDS = 30
MOST_LEASES = 128
LEASABLE = (S.CREATING, S.STARTING, S.RUNNING, S.RESUMING)
ENDED = (t.OperationState.SUCCEEDED, t.OperationState.FAILED)
HINTS = {
    Http.UNSUPPORTED_ON_RUNTIME: "this host's runtime cannot suspend",
    Http.MACHINE_NOT_RUNNING: "start it",
    Http.MACHINE_NOT_STOPPED: "stop it first",
    Http.NOT_FOUND: "nothing is left",
    S.SUSPENDED: "resume or delete it",
    S.DELETING: "nothing is left",
    S.DELETED: "nothing is left",
}


def stored(row: t.Idempotency) -> Response:
    return Response(row.response, row.status, media_type="application/json")


def keyed(request: Request, raw: bytes, answer) -> Response:
    key = request.headers.get("idempotency-key", "")
    if not (1 <= len(key) <= 128 and key.isascii() and key.isprintable()):
        message = "send an Idempotency-Key of 1 to 128 printable ASCII characters"
        raise ApiError(Http.BAD_REQUEST, message)
    mark = fingerprint(request.method, request.url.path, raw)
    state, now = request.app.state, datetime.now(UTC)
    key = f"{caller_id() or 'owner'}/{key}"
    with acting(state.store.transaction()) as tx:
        if first := tx.replay(key, mark):
            return stored(first)
        machine_id, status, payload = answer(tx, now)
        row = t.Idempotency(
            key=key, fingerprint=mark, status=status,
            response=json.dumps(payload), created_at=now,
        )  # fmt: skip
        tx.remember(row)
    state.converger.kick(machine_id)
    return stored(row)


def refusal(code: Http, kind: Kind, machine: t.Machine, active) -> ApiError:
    hint = HINTS.get(code) or HINTS.get(machine.state, f"{kind} is not allowed now")
    blocking = active if code is Http.OPERATION_CONFLICT else None
    capability = "suspend" if code is Http.UNSUPPORTED_ON_RUNTIME else None
    message = f"machine is {machine.state}; {hint}"
    return ApiError(code, message, bool(blocking), blocking and blocking.id, capability)


def refuse_no_room(
    state, tx, row: t.Machine, operation: t.Operation, fail_fast: bool
) -> None:
    budget, overhead = state.host.budget, state.runtime.capabilities().overhead_mib
    mine = Waiting(
        operation=operation, vcpus=row.vcpus, mem_mib=row.mem_mib + overhead
    )  # fmt: skip
    if not fits_an_empty_pool(mine.vcpus, mine.mem_mib, budget):
        message = (
            f"vcpus {row.vcpus} and memMiB {row.mem_mib} do not fit this pool; "
            f"it has {budget.vcpu_budget} and {budget.mem_budget_mib - overhead}"
        )
        raise ApiError(Http.SPEC_NOT_ALLOWED, message)
    slots = tx.slots()
    room = max(budget.max_instances - len(slots), 0)
    ahead = tx.wanting(overhead, room + 1, joined=False)
    granted = admit([*ahead, mine], slots, budget)
    if fail_fast and operation not in granted:
        raise ApiError(
            Http.NO_CAPACITY, "no slot is free now", True,
            retry_after=NO_CAPACITY_RETRY_SECONDS,
        )  # fmt: skip
    if tx.count_wanting() + 1 - len(granted) > state.host.max_queue:
        said = f"the queue is full at {state.host.max_queue}"
        raise ApiError(Http.QUOTA_EXCEEDED, said, True)


def act(
    request: Request, raw: bytes, kind: Kind, read, grace=None, fail_fast=False,
    accepted=lambda *_: None,
) -> Response:  # fmt: skip
    state = request.app.state
    runtime = state.runtime

    def answer(tx, now: datetime) -> tuple[t.MachineId, int, dict[str, object]]:
        machine = read(tx, now)
        outcome = lifecycle.request(
            machine, kind, runtime.capabilities(), now=now, grace_seconds=grace,
            operation_id=t.OperationId(f"op_{ulid()}"),
        )  # fmt: skip
        active = tx.active_operation(machine.id)
        if isinstance(outcome, Http):
            raise refusal(outcome, kind, machine, active)
        if isinstance(outcome, t.Machine) and kind is Kind.DELETE:
            return machine.id, 202, wire.operation(state, tx, active)
        if isinstance(outcome, t.Machine):
            return machine.id, 200, wire.machine(state, tx, machine)
        row, operation = outcome
        operation = replace(operation, token_id=caller_id())
        if row.desired_state is t.DesiredState.RUNNING:
            if state.converger.draining:
                said = "hostboxd is draining; it starts nothing until the drain ends"
                raise ApiError(Http.HOST_UNAVAILABLE, said, True)
            refuse_no_room(state, tx, row, operation, fail_fast)
        if kind is Kind.CREATE:
            tx.insert_machine(row)
            tx.insert_operation(operation)
        else:
            tx.submit(machine, row, operation)
        accepted(tx, row, operation)
        return machine.id, 202, wire.operation(state, tx, operation)

    return keyed(request, raw, answer)


async def refresh_templates(state) -> tuple[t.Template, ...]:
    with suppress(RuntimeUnavailable):
        state.templates = tuple(await state.runtime.list_templates())
    return state.templates


def chosen(templates: tuple[t.Template, ...], ref: str) -> t.Template:
    id, _, version = ref.partition("@")
    found = [x for x in templates if x.id == id and version in ("", x.version)]
    if not found:
        message = (
            f"template {ref} is not on this host; run hostbox template install {id}"
        )
        raise ApiError(Http.NOT_FOUND, message)
    return found[-1]


def refuse_reserved(body: wire.Settings) -> None:
    for name, value in body.reserved().items():
        if value:
            raise ApiError(Http.FEATURE_DISABLED, f"{name} is reserved for later")


def refuse_oversize(machine: t.Machine, host: Host, overhead_mib: int) -> None:
    budget = host.budget
    memory = min(host.max_machine_mem_mib, budget.mem_budget_mib - overhead_mib)
    for name, size, most in (
        ("vcpus", machine.vcpus, min(host.max_machine_vcpus, budget.vcpu_budget)),
        ("memMiB", machine.mem_mib, memory),
        ("persistentDiskGiB", machine.disk_gib, host.disk_budget_gib),
    ):
        if size > most:
            message = f"{name} is {size}; this host allows at most {most}"
            raise ApiError(Http.SPEC_NOT_ALLOWED, message)


def refuse_full_disk(state) -> None:
    used, budget = state.reconciler.disk_use_bytes, state.host.disk_budget_gib
    if used > budget * 2**30:
        taken = f"disks and snapshots take {used / 2**30:.1f} GiB of {budget} GiB"
        raise ApiError(Http.QUOTA_EXCEEDED, f"the disk budget is spent: {taken}")


def busy(snapshot: t.Snapshot, blocking: t.Operation | None) -> ApiError:
    said = f"snapshot {snapshot.name} is {snapshot.state}"
    if blocking is None:
        return ApiError(Http.OPERATION_CONFLICT, said)
    said = f"{said}; {blocking.type} operation {blocking.id} is using it"
    return ApiError(Http.OPERATION_CONFLICT, said, True, blocking.id)


def saving(tx, snapshot: t.Snapshot) -> t.Operation | None:
    if snapshot.state is t.SnapshotState.SAVING:
        return tx.active_operation(snapshot.machine_id)
    return None


def source_of(tx, ref: str | None) -> t.Snapshot | None:
    if ref is None:
        return None
    snapshot = find_snapshot(tx, ref)
    if snapshot.state is not t.SnapshotState.READY:
        raise busy(snapshot, saving(tx, snapshot))
    return snapshot


def template_ref(source: t.Snapshot | None, body: wire.Create) -> str:
    if source is None or "templateId" in body.model_fields_set:
        return body.templateId
    return f"{source.template_id}@{source.template_version}"


def disk_size(source: t.Snapshot | None, body: wire.Create) -> int:
    asked = body.persistentDiskGiB
    if source is None:
        return asked
    if "persistentDiskGiB" not in body.model_fields_set:
        return source.disk_gib
    if asked < source.disk_gib:
        said = f"snapshot {source.name} needs at least {source.disk_gib}"
        raise ApiError(Http.BAD_REQUEST, f"persistentDiskGiB: {asked}; {said}")
    return asked


def applied(machine: t.Machine, body: wire.Settings, now: datetime) -> t.Machine:
    given = dict(
        name=body.name, priority=body.priority, idle_action=body.idleAction,
        idle_after_seconds=body.idleAfterSeconds, max_run_minutes=body.maxRunMinutes,
        metadata=body.metadata,
    )  # fmt: skip
    row = replace(machine, **{k: v for k, v in given.items() if v is not None})
    seconds = body.deleteAfterSeconds
    if seconds is None:
        return row
    return replace(row, delete_at=now + timedelta(seconds=seconds) if seconds else None)


def draft(template: t.Template, body: wire.Create, now: datetime) -> t.Machine:
    return applied(t.Machine(**dict.fromkeys(f.name for f in fields(t.Machine)) | dict(
        id=f"m_{ulid()}", name=f"m-{secrets.token_hex(4)}",
        state=t.MachineState.CREATING, desired_state=t.DesiredState(body.desiredState),
        revision=0, template_id=template.id, template_version=template.version,
        template_digest=template.digest, vcpus=body.vcpus,
        mem_mib=body.memMiB or max(512, template.min_mem_mib),
        disk_gib=body.persistentDiskGiB, priority=t.Priority.BATCH,
        idle_action=t.IdleAction.STOP, idle_after_seconds=1800, max_run_minutes=480,
        egress_mode=t.EgressMode.NONE, egress_hosts=(), secrets=(), metadata={},
        env=body.env, last_activity_at=now, created_at=now, updated_at=now,
    )), body, now)  # fmt: skip


async def create_machine(request: Request) -> Response:
    raw = await request.body()
    body = wire.Create.parse(raw)
    refuse_reserved(body)
    state = request.app.state
    overhead = state.runtime.capabilities().overhead_mib
    templates = await refresh_templates(state)

    def read(tx, now: datetime) -> t.Machine:
        refuse_past_limit(tx)
        source = source_of(tx, body.snapshotId)
        machine = replace(
            draft(chosen(templates, template_ref(source, body)), body, now),
            disk_gib=disk_size(source, body),
            snapshot_id=source and source.id,
            token_id=caller_id(),
        )
        refuse_oversize(machine, state.host, overhead)
        refuse_full_disk(state)
        return machine

    return act(request, raw, Kind.CREATE, read, fail_fast=body.failFast)


def page(name: str, rows: list, limit: int, show) -> Response:
    more, rows = len(rows) > limit, rows[:limit]
    cursor = rows[-1].id if more else None
    return JSONResponse({name: [show(r) for r in rows], "nextCursor": cursor})


def labels(request: Request) -> list[tuple[str, str]]:
    pairs = [x.partition(":") for x in request.query_params.getlist("metadata")]
    if not all(colon for _, colon, _ in pairs):
        raise ApiError(Http.BAD_REQUEST, "metadata filters are written key:value")
    return [(key, value) for key, _, value in pairs]


async def healthz(_: Request) -> Response:
    return JSONResponse(
        {"service": "hostboxd", "status": "ok", "version": version("hostbox")}
    )


async def get_host(request: Request) -> Response:
    return JSONResponse(wire.host(request.app.state))


async def list_templates(request: Request) -> Response:
    templates = await refresh_templates(request.app.state)
    return JSONResponse({"templates": [wire.template(x) for x in templates]})


async def list_machines(request: Request) -> Response:
    asked, state = wire.query(request, wire.MachinePage), request.app.state
    wanted, mine = labels(request), owned_by()
    with state.store.transaction() as tx:
        rows = tx.machine_page(asked.state, wanted, asked.cursor, asked.limit + 1, mine)
        return page("machines", rows, asked.limit, partial(wire.machine, state, tx))


async def get_machine(request: Request, id: str) -> Response:
    state = request.app.state
    with state.store.transaction() as tx:
        return JSONResponse(wire.machine(state, tx, find(tx, id)))


async def patch_machine(request: Request, id: str) -> Response:
    raw = await request.body()
    body = wire.Patch.parse(raw)
    refuse_beyond_a_machine(body)
    refuse_reserved(body)
    state = request.app.state

    def answer(tx, now: datetime) -> tuple[t.MachineId, int, dict[str, object]]:
        machine = find(tx, id)
        if machine.state in (S.DELETING, S.DELETED):
            message = f"machine is {machine.state}; nothing is left to change"
            raise ApiError(Http.OPERATION_CONFLICT, message)
        cannot = not state.runtime.capabilities().suspend
        if cannot and body.idleAction is t.IdleAction.SUSPEND:
            code = Http.UNSUPPORTED_ON_RUNTIME
            raise ApiError(code, HINTS[code], capability="suspend")
        changed = replace(applied(machine, body, now), updated_at=now)
        return machine.id, 200, wire.machine(state, tx, tx.write_machine(changed))

    return keyed(request, raw, answer)


def lifecycle_route(kind: Kind, shape: type[wire.Body] = wire.Body):
    async def handler(request: Request, id: str) -> Response:
        raw = await request.body()
        grace = getattr(shape.parse(raw), "timeoutSeconds", None)

        def read(tx, _: datetime) -> t.Machine:
            machine = find(tx, id)
            named = request.headers.get("x-confirm-delete")
            if kind is Kind.DELETE and named not in (machine.id, machine.name):
                message = "send X-Confirm-Delete with the machine's id or name"
                raise ApiError(Http.DELETE_CONFIRMATION_REQUIRED, message)
            return machine

        return act(request, raw, kind, read, grace)

    return handler


async def save_snapshot(request: Request, id: str) -> Response:
    raw = await request.body()
    name = wire.SaveSnapshot.parse(raw).name
    state = request.app.state

    def read(tx, _: datetime) -> t.Machine:
        refuse_full_disk(state)
        return find(tx, id)

    def accepted(tx, row: t.Machine, operation: t.Operation) -> None:
        tx.insert_snapshot(t.Snapshot(
            id=lifecycle.snapshot_of(operation), name=name, machine_id=row.id,
            template_id=row.template_id, template_version=row.template_version,
            disk_gib=row.disk_gib, size_bytes=0, state=t.SnapshotState.SAVING,
            created_at=operation.created_at, token_id=caller_id(),
        ))  # fmt: skip

    return act(request, raw, Kind.SNAPSHOT, read, accepted=accepted)


async def list_snapshots(request: Request) -> Response:
    with request.app.state.store.transaction() as tx:
        rows = [wire.snapshot(s) for s in tx.snapshots() if sees(s)]
    return JSONResponse({"snapshots": rows})


async def get_snapshot(request: Request, id: str) -> Response:
    with request.app.state.store.transaction() as tx:
        return JSONResponse(wire.snapshot(find_snapshot(tx, id)))


async def delete_snapshot(request: Request, id: str) -> Response:
    raw = await request.body()

    def answer(tx, _: datetime) -> tuple[t.MachineId, int, dict[str, object]]:
        snapshot = find_snapshot(tx, id)
        named = request.headers.get("x-confirm-delete")
        if named not in (snapshot.id, snapshot.name):
            message = "send X-Confirm-Delete with the snapshot's id or name"
            raise ApiError(Http.DELETE_CONFIRMATION_REQUIRED, message)
        if blocking := saving(tx, snapshot) or tx.copying_from(snapshot.id):
            raise busy(snapshot, blocking)
        tx.retire_snapshot(snapshot.id)
        return snapshot.machine_id, 200, {"deleted": True}

    response = keyed(request, raw, answer)
    await request.app.state.reconciler.sweep_snapshots()
    return response


def touched(machine: t.Machine, now: datetime) -> t.Machine:
    return replace(machine, last_activity_at=now, updated_at=now)


async def hold_lease(request: Request, id: str) -> Response:
    lease_id = wire.lease_id(request.path_params["leaseId"])
    ttl = wire.Lease.parse(await request.body()).ttlSeconds
    now = datetime.now(UTC)
    ends = now + timedelta(seconds=ttl)
    with acting(request.app.state.store.transaction()) as tx:
        machine = find(tx, id)
        if machine.state not in LEASABLE:
            hint = HINTS.get(machine.state, HINTS[Http.MACHINE_NOT_RUNNING])
            message = f"machine is {machine.state}; {hint}"
            raise ApiError(Http.MACHINE_NOT_RUNNING, message)
        lease = t.Lease(machine_id=machine.id, lease_id=lease_id, expires_at=ends)
        if not tx.hold_lease(lease, now, MOST_LEASES):
            said = f"a machine has at most {MOST_LEASES} leases"
            raise ApiError(Http.QUOTA_EXCEEDED, said)
        tx.write_machine(touched(machine, now))
    return JSONResponse({"leaseId": lease_id, "expiresAt": wire.stamp(ends)})


async def release_lease(request: Request, id: str) -> Response:
    lease_id = request.path_params["leaseId"]
    with acting(request.app.state.store.transaction()) as tx:
        machine = find(tx, id)
        if tx.release_lease(machine.id, lease_id):
            tx.write_machine(touched(machine, datetime.now(UTC)))
    return Response(status_code=204)


async def reap_now(request: Request) -> Response:
    state = request.app.state
    refuse_to_act(state.store)
    reaper = state.reaper.reap()
    reconciler = await listing(state.reconciler.tick())
    return JSONResponse({"reaper": reaper, "reconciler": reconciler})


async def listing(pending: Awaitable[dict[str, object]]) -> dict[str, object]:
    try:
        return await pending
    except RuntimeUnavailable as why:
        said = f"cannot list the runtime: {why.reason}"
        raise ApiError(Http.HOST_UNAVAILABLE, said, True) from why


async def gc(request: Request) -> Response:
    body = wire.Gc.parse(await request.body())
    sweep = request.app.state.reconciler.gc(body.disks, body.snapshots)
    return JSONResponse(await listing(sweep))


async def drain(request: Request) -> Response:
    resume = wire.Drain.parse(await request.body()).resume
    state = request.app.state
    refuse_to_act(state.store)
    state.converger.drain(not resume)
    if not resume:
        state.reaper.reap()
    return JSONResponse(wire.host(state))


async def get_operation(request: Request, id: str) -> Response:
    wait, state = wire.query(request, wire.Wait).wait, request.app.state
    deadline, first = monotonic() + wait, None
    while True:
        with state.store.transaction() as tx:
            refuse_an_ended_caller(tx)
            operation = tx.operation(id)
            if not (operation and sees(operation, tx.machine(operation.machine_id))):
                raise ApiError(Http.NOT_FOUND, f"no operation {id}")
            seen = operation.state, operation.phase
            first = first or seen
            ended = operation.state in ENDED or seen != first
            if ended or monotonic() >= deadline:
                return JSONResponse(wire.operation(state, tx, operation))
        await asyncio.sleep(WAIT_POLL_SECONDS)


async def list_operations(request: Request) -> Response:
    asked, state = wire.query(request, wire.OperationPage), request.app.state
    with state.store.transaction() as tx:
        machine = asked.machineId and find(tx, asked.machineId).id
        rows = tx.operation_page(
            machine, asked.state, asked.cursor, asked.limit + 1, owned_by()
        )
        show = partial(wire.operation, state, tx)
        return page("operations", rows, asked.limit, show)


ROUTES = (
    ("GET", "/healthz", healthz),
    ("POST", "/v1/admin/pair", make_code),
    ("POST", "/v1/pair", pair),
    ("POST", "/v1/admin/tokens", create_token),
    ("GET", "/v1/admin/tokens", list_tokens),
    ("DELETE", "/v1/admin/tokens/{id}", revoke_token),
    ("GET", "/v1/host", get_host),
    ("GET", "/v1/pool", get_pool),
    ("GET", "/metrics", get_metrics),
    ("GET", "/v1/machines/{id}/metrics", machine_metrics),
    ("GET", "/v1/events/stream", stream_events),
    ("GET", "/v1/templates", list_templates),
    ("GET", "/v1/operations", list_operations),
    ("GET", "/v1/operations/{id}", get_operation),
    ("POST", "/v1/admin/reap", reap_now),
    ("POST", "/v1/admin/drain", drain),
    ("POST", "/v1/admin/gc", gc),
    ("POST", "/v1/machines", create_machine),
    ("GET", "/v1/machines", list_machines),
    ("GET", "/v1/machines/{id}", get_machine),
    ("PATCH", "/v1/machines/{id}", patch_machine),
    ("DELETE", "/v1/machines/{id}", lifecycle_route(Kind.DELETE)),
    ("POST", "/v1/machines/{id}/start", lifecycle_route(Kind.START)),
    ("POST", "/v1/machines/{id}/stop", lifecycle_route(Kind.STOP, wire.Stop)),
    ("POST", "/v1/machines/{id}/suspend", lifecycle_route(Kind.SUSPEND)),
    ("POST", "/v1/machines/{id}/resume", lifecycle_route(Kind.RESUME)),
    ("PUT", "/v1/machines/{id}/activity-leases/{leaseId}", hold_lease),
    ("DELETE", "/v1/machines/{id}/activity-leases/{leaseId}", release_lease),
    ("POST", "/v1/machines/{id}/exec", exec_machine),
    ("GET", "/v1/machines/{id}/files", get_files),
    ("PUT", "/v1/machines/{id}/files", put_file),
    ("GET", "/v1/machines/{id}/files/content", read_content),
    ("POST", "/v1/machines/{id}/snapshots", save_snapshot),
    ("GET", "/v1/snapshots", list_snapshots),
    ("GET", "/v1/snapshots/{id}", get_snapshot),
    ("DELETE", "/v1/snapshots/{id}", delete_snapshot),
)
