"""Validate machine and snapshot requests and submit lifecycle operations."""

import asyncio
import json
import logging
import secrets
from collections import Counter
from collections.abc import Awaitable, Collection
from contextlib import suppress
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from importlib.metadata import version
from time import monotonic
from typing import Literal

from fastapi import Request, Response
from fastapi.responses import JSONResponse

from hostbox.api import wire
from hostbox.api.audit import list_audit
from hostbox.api.auth import (
    CALLER,
    acted,
    caller_id,
    owned_by,
    refuse_an_ended_caller,
    refuse_beyond_a_machine,
    refuse_beyond_the_template,
    refuse_naming_a_secret,
    refuse_past_limit,
    refuse_to_act,
    sees,
)
from hostbox.api.browser import browser_action, browser_snapshot
from hostbox.api.dashboard import (
    dashboard,
    machine_page,
    open_session,
    screen_page,
    script,
)
from hostbox.api.desktop import desktop, desktop_action, screenshot
from hostbox.api.egress import machine_egress
from hostbox.api.errors import ApiError
from hostbox.api.exec import exec_machine
from hostbox.api.files import get_files, put_file, read_content
from hostbox.api.host import Host
from hostbox.api.lookup import FOUND, RUN, find, find_snapshot, shown, ulid
from hostbox.api.pair import make_code, pair
from hostbox.api.ports import ask_access
from hostbox.api.secrets import delete_secret, list_secrets, put_secret
from hostbox.api.tokens import create_token, list_tokens, revoke_token
from hostbox.api.viewing import mint
from hostbox.api.watch import (
    get_metrics,
    get_pool,
    held_gib,
    machine_metrics,
    stream_events,
)
from hostbox.domain import lifecycle
from hostbox.domain import types as t
from hostbox.domain.admission import Waiting, admit, fits_an_empty_pool, short
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as Kind
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.store.store import Transaction, fingerprint

WAIT_POLL_SECONDS = 0.05
NO_CAPACITY_RETRY_SECONDS = 30
MOST_LEASES = 128
ROOTED = "disks, snapshots, and template roots"
ROOTS = (
    " (hostbox template ls says what names each version, and hostbox admin gc "
    "--templates --yes removes the older ones nothing names)"
)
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


def named(machine_id: str | None) -> None:
    """The machine a request acted on, for its entry in the trail."""
    if machine_id and (found := FOUND.get()) is not None:
        found["machine"] = machine_id


def stored(row: t.Idempotency) -> Response:
    return Response(row.response, row.status, media_type="application/json")


async def keyed(request: Request, raw: bytes, answer) -> Response:
    """Commit the change and its replayable response in one transaction."""
    key = request.headers.get("idempotency-key", "")
    if not (1 <= len(key) <= 128 and key.isascii() and key.isprintable()):
        message = "send an Idempotency-Key of 1 to 128 printable ASCII characters"
        raise ApiError(Http.BAD_REQUEST, message)
    mark = fingerprint(request.method, request.url.path, raw)
    state, now = request.app.state, datetime.now(UTC)
    key = f"{'batch' if RUN.get() else caller_id() or 'owner'}/{key}"

    def step(tx) -> tuple[t.MachineId | None, t.Idempotency]:
        if first := tx.replay(key, mark):
            state.store.reported()
            said = json.loads(first.response)  # an operation's, or a machine's own
            named(said.get("machineId", said.get("id")))
            return None, first
        machine_id, status, payload = answer(tx, now)
        named(machine_id)
        row = t.Idempotency(
            key=key, fingerprint=mark, status=status,
            response=json.dumps(payload), created_at=now,
        )  # fmt: skip
        tx.remember(row)
        return machine_id, row

    def kick(done: tuple[t.MachineId | None, t.Idempotency]) -> None:
        """A replay kicks every active operation, as a restart does: a kick finds
        nothing to do for one already driven."""
        if done[0]:
            state.converger.kick(done[0])
        else:
            state.converger.recover()

    _, row = await acted(state.store, step, kick)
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
    if fail_fast and (why := short(mine, ahead, slots, budget, overhead)):
        raise ApiError(
            Http.NO_CAPACITY, f"no room for it now: {why}", True,
            retry_after=NO_CAPACITY_RETRY_SECONDS,
        )  # fmt: skip
    if tx.count_wanting() + 1 - len(granted) > state.host.max_queue:
        said = f"the queue is full at {state.host.max_queue}"
        raise ApiError(Http.QUOTA_EXCEEDED, said, True)


async def act(
    request: Request, raw: bytes, kind: Kind, read, grace=None, fail_fast=False,
    accepted=lambda *_: None,
) -> Response:  # fmt: skip
    """Apply a lifecycle request and return the machine or its pending operation."""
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
            if why := state.converger.unwalled():
                raise ApiError(Http.HOST_UNAVAILABLE, why, True, retry_after=2)
            refuse_no_room(state, tx, row, operation, fail_fast)
        if kind is Kind.CREATE:
            tx.insert_machine(row)
            tx.insert_operation(operation)
            if run := RUN.get():  # in the commit that makes it, so no stop loses it
                sql = "UPDATE runs SET machine_id = ? WHERE batch_id = ? AND idx = ?"
                tx._conn.execute(sql, (row.id, *run))
        else:
            tx.submit(machine, row, operation)
        accepted(tx, row, operation)
        return machine.id, 202, wire.operation(state, tx, operation)

    return await keyed(request, raw, answer)


async def refresh_templates(state) -> tuple[t.Template, ...]:
    at = monotonic()
    with suppress(RuntimeUnavailable):
        listed = tuple(await state.runtime.list_templates())
        if at >= state.templates_at:  # a listing begun later has the say
            state.templates, state.templates_at = listed, at
    return state.templates


async def templates_for(state, ref: str | None) -> tuple[tuple[t.Template, ...], float]:
    """What a create chooses from, and when it was read. A runtime that finds a
    version by its tag gives the newest and the one the ref names, which stand where
    the listing held agrees on both, so a create costs no listing; else a listing."""
    find, at = getattr(state.runtime, "find_template", None), monotonic()
    if find is not None and ref is not None:
        id, _, version = ref.partition("@")
        held = [x for x in state.templates if x.id == id]
        named = [x for x in held if version in ("", x.version)]
        with suppress(RuntimeUnavailable):
            asked = [find(id, "")] + ([find(id, version)] if version else [])
            asked = [asyncio.ensure_future(x) for x in asked]
            try:
                found = await asyncio.gather(*asked)
            finally:  # one that failed leaves no other reading
                [x.cancel() for x in asked]
                await asyncio.gather(*asked, return_exceptions=True)
            newest, one = found[0], found[-1]
            if (
                newest
                and one
                and named
                and (newest.digest, one.digest) == (held[-1].digest, named[-1].digest)
            ):
                return (newest, one), at
    return await refresh_templates(state), state.templates_at


def not_here(ref: str, kind: str) -> str:
    """Names what makes the template on this host's runtime: only `base` is carried
    built, the release carries the sources of hostbox's others, and on Firecracker a
    template is a root filesystem the host's Docker exports."""
    id = ref.partition("@")[0]
    said = f"template {ref} is not on this host"
    if id == "base":
        return f"{said}; run hostbox template install base"
    if id not in t.SOURCES:
        return (
            f"{said}, and hostbox has none by that name; make one on a Docker host "
            f"with hostbox template build {id} --dockerfile PATH"
        )
    if kind == "firecracker":
        return f"{said}; run sudo hostbox template build {id} on the host, with Docker"
    return f"{said}; run hostbox template build {id} on the host"


def chosen(templates: tuple[t.Template, ...], ref: str, kind: str) -> t.Template:
    id, _, version = ref.partition("@")
    found = [x for x in templates if x.id == id and version in ("", x.version)]
    if not found:
        raise ApiError(Http.NOT_FOUND, not_here(ref, kind))
    return found[-1]


def refuse_secrets_off_the_allowlist(secrets, mode: str | None) -> None:
    if secrets and mode != t.EgressMode.ALLOWLIST:
        raise ApiError(
            Http.BAD_REQUEST, "secrets: a secret needs egress.mode allowlist"
        )


def egress_update(tx, machine: t.Machine, changed: t.Machine, now: datetime, caps):
    """A running machine's new hosts go to its proxy. Its mode cannot change: a
    guest's network is fixed when it starts."""
    if active := tx.active_operation(machine.id):
        said = f"machine is {machine.state}; wait for its operation, then send egress"
        raise ApiError(Http.OPERATION_CONFLICT, said, True, active.id)
    if machine.state is S.STOPPED:
        return None
    if changed.egress_mode is not machine.egress_mode:
        said = f"machine is {machine.state}; stop it to change egress.mode"
        raise ApiError(Http.OPERATION_CONFLICT, said)
    if machine.state is not S.RUNNING or machine.egress_mode is t.EgressMode.NONE:
        return None
    _, operation = lifecycle.request(
        machine, Kind.UPDATE_EGRESS, caps, now=now,
        operation_id=t.OperationId(f"op_{ulid()}"),
    )  # fmt: skip
    return replace(operation, token_id=caller_id())


def most_vcpus(host: Host) -> int:
    return min(host.max_machine_vcpus, host.budget.vcpu_budget)


def refuse_oversize(machine: t.Machine, host: Host, overhead_mib: int) -> None:
    budget = host.budget
    memory = min(host.max_machine_mem_mib, budget.mem_budget_mib - overhead_mib)
    for name, size, most in (
        ("vcpus", machine.vcpus, most_vcpus(host)),
        ("memMiB", machine.mem_mib, memory),
        ("persistentDiskGiB", machine.disk_gib, host.disk_budget_gib),
    ):
        if size > most:
            message = f"{name} is {size}; this host allows at most {most}"
            raise ApiError(Http.SPEC_NOT_ALLOWED, message)


DEFAULT_DISK_GIB = wire.Create.model_fields["persistentDiskGiB"].default


def default_disk_gib(state, tx) -> int:
    """The default, or what the budget can still give where disks are limited, but
    never under 1 GiB, so that a refusal names the smallest disk."""
    budget = state.host.disk_budget_gib
    if state.runtime.capabilities().disk_limit:
        taken = held_gib(state, tx) * 2**30 + state.reconciler.template_bytes
        budget = (budget * 2**30 - taken) // 2**30
    return max(min(DEFAULT_DISK_GIB, budget), 1)


def refuse_full_disk(state, tx, adding_gib: int) -> None:
    used, budget = state.reconciler.disk_use_bytes, state.host.disk_budget_gib
    roots = state.reconciler.template_bytes
    if used > budget * 2**30:
        what = ROOTED if roots else "disks and snapshots"
        taken = f"{what} take {used / 2**30:.1f} GiB of {budget} GiB"
        if roots:
            taken += f", {roots / 2**30:.1f} GiB of it template roots{ROOTS}"
        raise ApiError(Http.QUOTA_EXCEEDED, f"the disk budget is spent: {taken}")
    if not state.runtime.capabilities().disk_limit:
        return
    held = held_gib(state, tx)
    if held * 2**30 + roots + adding_gib * 2**30 > budget * 2**30:
        them = f", template roots take {roots / 2**30:.1f} GiB{ROOTS}" * bool(roots)
        raise ApiError(Http.QUOTA_EXCEEDED, (
            f"the disk budget is spent: disks and snapshots hold {held} GiB of "
            f"{budget} GiB{them}, and this needs {adding_gib} GiB more; delete a "
            "machine or a snapshot" + ", or ask for a smaller disk" * (adding_gib > 1)
        ))  # fmt: skip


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


def source_of(tx, ref: str | None, gone: Collection[str]) -> t.Snapshot | None:
    if ref is None:
        return None
    snapshot = find_snapshot(tx, ref)
    if snapshot.state is not t.SnapshotState.READY:
        raise busy(snapshot, saving(tx, snapshot))
    if snapshot.id in gone:
        raise ApiError(Http.OPERATION_CONFLICT, (
            f"snapshot {snapshot.name} is missing: the host no longer has its copy, "
            "as when another tool removed its volumes or its folder, and nothing can "
            f"be made from it; delete it with hostbox snapshot rm {snapshot.name}"
        ))  # fmt: skip
    return snapshot


def template_ref(source: t.Snapshot | None, body: wire.Create) -> str:
    if source is None or "templateId" in body.model_fields_set:
        return body.templateId
    return f"{source.template_id}@{source.template_version}"


def asked_ref(state, body: wire.Create) -> str | None:
    if body.snapshotId is None or "templateId" in body.model_fields_set:
        return body.templateId
    with state.store.read() as tx, suppress(ApiError):
        snapshot = find_snapshot(tx, body.snapshotId)
        return f"{snapshot.template_id}@{snapshot.template_version}"
    return None


def disk_size(state, tx, source: t.Snapshot | None, body: wire.Create) -> int:
    asked = body.persistentDiskGiB
    if "persistentDiskGiB" not in body.model_fields_set:
        return source.disk_gib if source else default_disk_gib(state, tx)
    if source is None:
        return asked
    if asked < source.disk_gib:
        said = f"snapshot {source.name} needs at least {source.disk_gib}"
        raise ApiError(Http.BAD_REQUEST, f"persistentDiskGiB: {asked}; {said}")
    return asked


def applied(machine: t.Machine, body: wire.Settings, now: datetime) -> t.Machine:
    given = dict(
        name=body.name, priority=body.priority, idle_action=body.idleAction,
        idle_after_seconds=body.idleAfterSeconds, max_run_minutes=body.maxRunMinutes,
        start_on_boot=body.startOnBoot, metadata=body.metadata,
        secrets=None if body.secrets is None else tuple(body.secrets),
    )  # fmt: skip
    row = replace(machine, **{k: v for k, v in given.items() if v is not None})
    seconds = body.deleteAfterSeconds
    if seconds is None:
        return row
    return replace(row, delete_at=now + timedelta(seconds=seconds) if seconds else None)


MAX_HOSTS = 64


def egress_hosts(template: t.Template, egress: wire.Egress) -> tuple[str, ...]:
    if egress.mode == "none":
        return tuple(egress.hosts)
    hosts = tuple(dict.fromkeys((*template.egress_hosts, *egress.hosts)))
    if len(hosts) > MAX_HOSTS:
        said = f"egress: the template's hosts and the hosts sent come to {len(hosts)}"
        raise ApiError(Http.BAD_REQUEST, f"{said}, more than {MAX_HOSTS}")
    return hosts


def draft(
    template: t.Template, body: wire.Create, now: datetime, most_vcpus: int
) -> t.Machine:
    egress = body.egress or wire.Egress()
    return applied(t.Machine(**dict.fromkeys(f.name for f in fields(t.Machine)) | dict(
        id=f"m_{ulid()}", name=f"m-{secrets.token_hex(4)}",
        state=t.MachineState.CREATING, desired_state=t.DesiredState(body.desiredState),
        revision=0, template_id=template.id, template_version=template.version,
        template_digest=template.digest,
        vcpus=body.vcpus or min(template.vcpus, most_vcpus),
        mem_mib=body.memMiB or max(512, template.min_mem_mib),
        disk_gib=body.persistentDiskGiB, priority=t.Priority.BATCH,
        idle_action=t.IdleAction.STOP, idle_after_seconds=1800, max_run_minutes=480,
        start_on_boot=False,
        egress_mode=t.EgressMode(egress.mode),
        egress_hosts=egress_hosts(template, egress),
        secrets=(), metadata={},
        env=body.env, last_activity_at=now, created_at=now, updated_at=now,
    )), body, now)  # fmt: skip


class Moved(Exception):
    """The template a create must choose from is not the one it looked up."""


async def create_machine(request: Request) -> Response:
    raw = await request.body()
    body = wire.Create.parse(raw)
    refuse_naming_a_secret(body)
    refuse_secrets_off_the_allowlist(body.secrets, body.egress and body.egress.mode)
    state = request.app.state
    overhead = state.runtime.capabilities().overhead_mib
    looked = asked_ref(state, body)
    templates, listed_at = await templates_for(state, looked)

    def read(tx, now: datetime) -> t.Machine:
        refuse_past_limit(tx)
        source = source_of(tx, body.snapshotId, state.reconciler.gone)
        ref = template_ref(source, body)
        if ref != looked:  # the snapshot's name went to another under the lookup
            raise Moved(ref)
        template = chosen(templates, ref, state.runtime.kind)
        gone = state.reconciler.reclaiming.get((template.id, template.version), -1)
        if listed_at < gone:  # listed before `admin gc` removed it
            raise ApiError(Http.NOT_FOUND, not_here(ref, state.runtime.kind))
        refuse_beyond_the_template(body, template)
        if (body.memMiB or template.min_mem_mib) < template.min_mem_mib:
            said = f"memMiB: {template.id} needs at least {template.min_mem_mib}"
            raise ApiError(Http.BAD_REQUEST, said)
        machine = replace(
            draft(template, body, now, most_vcpus(state.host)),
            disk_gib=disk_size(state, tx, source, body),
            snapshot_id=source and source.id,
            token_id=caller_id(),
        )
        refuse_oversize(machine, state.host, overhead)
        refuse_full_disk(state, tx, machine.disk_gib)
        return machine

    while True:
        try:
            return await act(request, raw, Kind.CREATE, read, fail_fast=body.failFast)
        except Moved as moved:  # a listing, which holds whatever it names now
            looked = moved.args[0]
            templates, listed_at = await refresh_templates(state), state.templates_at


Listed = Literal["machines", "operations"]


def page(
    tx: Transaction, name: Listed, rows: list, limit: int, show, **also
) -> Response:
    more, rows = len(rows) > limit, rows[:limit]
    cursor = str(tx.position(name, rows[-1].id)) if more else None
    return JSONResponse({name: [show(r) for r in rows], "nextCursor": cursor} | also)


def after(tx: Transaction, name: Listed, cursor: str | None) -> int | None:
    """A position, which outlives its row, or the id of a row still there."""
    if cursor is None:
        return None
    if cursor.isascii() and cursor.isdigit() and len(cursor) <= 18:
        return int(cursor)
    if (found := tx.position(name, cursor)) is None:
        said = f"cursor {cursor} names no row now: list again without a cursor"
        raise ApiError(Http.BAD_REQUEST, said)
    return found


def labels(request: Request) -> list[tuple[str, str]]:
    pairs = [x.partition(":") for x in request.query_params.getlist("metadata")]
    if not all(colon for _, colon, _ in pairs):
        raise ApiError(Http.BAD_REQUEST, "metadata filters are written key:value")
    return [(key, value) for key, _, value in pairs]


async def healthz(request: Request) -> Response:
    looked = request.app.state.reconciler.first_look.is_set()
    status = "ok" if looked else "starting"
    said = {"service": "hostboxd", "status": status, "version": version("hostbox")}
    if down := request.app.state.converger.unwalled():
        said |= {"status": "degraded", "reason": down}
    return JSONResponse(said)


async def get_host(request: Request) -> Response:
    return JSONResponse(wire.host(request.app.state))


async def list_templates(request: Request) -> Response:
    templates = await refresh_templates(state := request.app.state)
    with state.store.read() as tx:
        rows = tx.live_machines()
        named = Counter((m.template_id, m.template_version) for m in rows)
        saved = Counter((s.template_id, s.template_version) for s in tx.snapshots())
    return JSONResponse({"templates": [
        wire.template(x, named[x.id, x.version], saved[x.id, x.version])
        for x in templates
    ]})  # fmt: skip


async def list_machines(request: Request) -> Response:
    asked, state = wire.query(request, wire.MachinePage), request.app.state
    wanted, mine = labels(request), owned_by()
    with state.store.read() as tx:
        before = after(tx, "machines", asked.cursor)
        rows = tx.machine_page(asked.state, wanted, before, asked.limit + 1, mine)
        show, token = partial(wire.machine, state, tx), CALLER.get()
        scope = token and token.scope
        return page(tx, "machines", rows, asked.limit, show, scope=scope)


async def get_machine(request: Request, id: str) -> Response:
    state = request.app.state
    with state.store.read() as tx:
        return JSONResponse(wire.machine(state, tx, find(tx, id)))


async def patch_machine(request: Request, id: str) -> Response:
    raw = await request.body()
    body = wire.Patch.parse(raw)
    refuse_beyond_a_machine(body)
    refuse_naming_a_secret(body)
    state = request.app.state
    templates = await refresh_templates(state) if body.egress else ()

    def answer(tx, now: datetime) -> tuple[t.MachineId, int, dict[str, object]]:
        machine = find(tx, id)
        if machine.state in (S.DELETING, S.DELETED):
            message = f"machine is {machine.state}; nothing is left to change"
            raise ApiError(Http.OPERATION_CONFLICT, message)
        refuse_stale(machine, request.headers.get("if-match"))
        cannot = not state.runtime.capabilities().suspend
        if cannot and body.idleAction is t.IdleAction.SUSPEND:
            code = Http.UNSUPPORTED_ON_RUNTIME
            raise ApiError(code, HINTS[code], capability="suspend")
        changed = replace(applied(machine, body, now), updated_at=now)
        if body.egress:
            ref = f"{machine.template_id}@{machine.template_version}"
            template = chosen(templates, ref, state.runtime.kind)
            refuse_beyond_the_template(body, template)
            hosts = egress_hosts(template, body.egress)
            mode = t.EgressMode(body.egress.mode)
            changed = replace(changed, egress_mode=mode, egress_hosts=hosts)
        mode = body.egress.mode if body.egress else machine.egress_mode
        refuse_secrets_off_the_allowlist(changed.secrets, mode)
        caps = state.runtime.capabilities()
        operation = body.egress and egress_update(tx, machine, changed, now, caps)
        if not operation:
            return machine.id, 200, wire.machine(state, tx, tx.write_machine(changed))
        tx.submit(machine, changed, operation)
        return machine.id, 200, wire.machine(state, tx, tx.machine(machine.id))

    return await keyed(request, raw, answer)


def refuse_stale(machine: t.Machine, asked: str | None) -> None:
    if asked is not None and asked != str(machine.revision):
        said = f"If-Match: the machine is at revision {machine.revision}, not {asked}"
        raise ApiError(Http.OPERATION_CONFLICT, f"{said}; read it and send again")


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

        return await act(request, raw, kind, read, grace)

    return handler


async def save_snapshot(request: Request, id: str) -> Response:
    raw = await request.body()
    name = wire.SaveSnapshot.parse(raw).name
    state = request.app.state

    def read(tx, _: datetime) -> t.Machine:
        machine = find(tx, id)
        refuse_full_disk(state, tx, machine.disk_gib)
        return machine

    def accepted(tx, row: t.Machine, operation: t.Operation) -> None:
        tx.insert_snapshot(saving_row(row, operation, name))

    return await act(request, raw, Kind.SNAPSHOT, read, accepted=accepted)


def saving_row(row: t.Machine, operation: t.Operation, name: str) -> t.Snapshot:
    return t.Snapshot(
        id=lifecycle.snapshot_of(operation), name=name, machine_id=row.id,
        template_id=row.template_id, template_version=row.template_version,
        disk_gib=row.disk_gib, size_bytes=0, state=t.SnapshotState.SAVING,
        created_at=operation.created_at, token_id=caller_id(),
    )  # fmt: skip


def child(parent: t.Machine, name: str, source: t.SnapshotId, now) -> t.Machine:
    return replace(
        parent, id=f"m_{ulid()}", name=name, state=S.CREATING,
        desired_state=t.DesiredState.STOPPED, revision=0, delete_at=None,
        snapshot_id=source, instance_id=None, last_activity_at=now,
        auto_stopped_at=None, run_started_at=None, ready_at=None,
        last_error_code=None, last_error_message=None, last_error_at=None,
        created_at=now, updated_at=now, token_id=caller_id(),
    )  # fmt: skip


async def fork_machine(request: Request, id: str) -> Response:
    """The snapshot is named by its id, which no caller's name can be, and that
    marks it as one nobody keeps."""
    raw = await request.body()
    body = wire.Fork.parse(raw)
    state = request.app.state
    caps = state.runtime.capabilities()

    def answer(tx, now: datetime) -> tuple[t.MachineId, int, dict[str, object]]:
        refuse_past_limit(tx, body.count)
        parent = find(tx, id)
        outcome = lifecycle.request(
            parent, Kind.SNAPSHOT, caps, now=now,
            operation_id=t.OperationId(f"op_{ulid()}"),
        )  # fmt: skip
        if isinstance(outcome, Http):
            active = tx.active_operation(parent.id)
            raise refusal(outcome, Kind.SNAPSHOT, parent, active)
        refuse_full_disk(state, tx, parent.disk_gib * (body.count + 1))
        row, operation = outcome
        operation = replace(operation, token_id=caller_id())
        source = lifecycle.snapshot_of(operation)
        tx.submit(parent, row, operation)
        tx.insert_snapshot(saving_row(row, operation, source))
        creates = []
        for n in range(1, body.count + 1):
            made, create = lifecycle.request(
                child(parent, f"{body.name}-{n}", source, now), Kind.CREATE, caps,
                now=now, operation_id=t.OperationId(f"op_{ulid()}"),
            )  # fmt: skip
            create = replace(create, token_id=caller_id())
            tx.insert_machine(made)
            tx.insert_operation(create)
            creates.append(wire.operation(state, tx, create))
        said = {"operations": creates, "copyOnWrite": caps.copy_on_write}
        return parent.id, 202, said

    return await keyed(request, raw, answer)


async def list_snapshots(request: Request) -> Response:
    with request.app.state.store.read() as tx:
        gone = request.app.state.reconciler.gone
        stuck = request.app.state.reconciler.stuck
        rows = [wire.snapshot(s, gone) for s in tx.snapshots() if shown(s, stuck)]
    return JSONResponse({"snapshots": rows})


async def get_snapshot(request: Request, id: str) -> Response:
    with request.app.state.store.read() as tx:
        gone = request.app.state.reconciler.gone
        stuck = request.app.state.reconciler.stuck
        return JSONResponse(wire.snapshot(find_snapshot(tx, id, stuck), gone))


async def delete_snapshot(request: Request, id: str) -> Response:
    raw = await request.body()

    def answer(tx, _: datetime) -> tuple[t.MachineId, int, dict[str, object]]:
        snapshot = find_snapshot(tx, id, request.app.state.reconciler.stuck)
        named = request.headers.get("x-confirm-delete")
        if named not in (snapshot.id, snapshot.name):
            message = "send X-Confirm-Delete with the snapshot's id or name"
            raise ApiError(Http.DELETE_CONFIRMATION_REQUIRED, message)
        if blocking := saving(tx, snapshot) or tx.copying_from(snapshot.id):
            raise busy(snapshot, blocking)
        tx.retire_snapshot(snapshot.id)
        return snapshot.machine_id, 200, {"deleted": True}

    response = await keyed(request, raw, answer)
    await request.app.state.reconciler.sweep_snapshots()
    return response


def touched(machine: t.Machine, now: datetime) -> t.Machine:
    return replace(machine, last_activity_at=now, updated_at=now)


async def hold_lease(request: Request, id: str) -> Response:
    lease_id = wire.lease_id(request.path_params["leaseId"])
    ttl = wire.Lease.parse(await request.body()).ttlSeconds
    now = request.app.state.now()  # the reaper's clock judges when a lease ends
    ends = now + timedelta(seconds=ttl)

    def step(tx) -> None:
        machine = find(tx, id)
        if machine.state not in LEASABLE:
            hint = HINTS.get(machine.state, HINTS[Http.MACHINE_NOT_RUNNING])
            message = f"machine is {machine.state}; {hint}"
            raise ApiError(Http.MACHINE_NOT_RUNNING, message)
        lease = t.Lease(machine_id=machine.id, lease_id=lease_id, expires_at=ends)
        if not tx.hold_lease(lease, now, MOST_LEASES):
            said = f"a machine has at most {MOST_LEASES} leases"
            raise ApiError(Http.QUOTA_EXCEEDED, said)
        tx.write_machine(touched(machine, datetime.now(UTC)))

    await acted(request.app.state.store, step)
    return JSONResponse({"leaseId": lease_id, "expiresAt": wire.stamp(ends)})


async def release_lease(request: Request, id: str) -> Response:
    lease_id, store = request.path_params["leaseId"], request.app.state.store

    def step(tx) -> None:
        machine = find(tx, id)
        if tx.release_lease(machine.id, lease_id):
            tx.write_machine(touched(machine, datetime.now(UTC)))
        else:
            store.reported()

    await acted(store, step)
    return Response(status_code=204)


async def reap_now(request: Request) -> Response:
    state = request.app.state
    refuse_to_act(state.store)
    reaper = await state.reaper.reap()
    reconciler = await listing(state.reconciler.tick(measure=True))
    return JSONResponse({"reaper": reaper, "reconciler": reconciler})


async def listing(pending: Awaitable[dict[str, object]]) -> dict[str, object]:
    try:
        return await pending
    except RuntimeUnavailable as why:
        logging.warning("reap: cannot list the runtime: %s", why.reason)
        said = "cannot list the runtime; hostboxd's log says why"
        raise ApiError(Http.HOST_UNAVAILABLE, said, True) from why


async def gc(request: Request) -> Response:
    body = wire.Gc.parse(await request.body())
    reconciler = request.app.state.reconciler
    sweep = reconciler.gc(body.disks, body.snapshots, body.templates)
    return JSONResponse(await listing(sweep))


async def drain(request: Request) -> Response:
    resume = wire.Drain.parse(await request.body()).resume
    state = request.app.state
    refuse_to_act(state.store)
    await state.converger.drain(not resume)
    if not resume:
        await state.reaper.reap()
    return JSONResponse(wire.host(state))


async def get_operation(request: Request, id: str) -> Response:
    wait, state = wire.query(request, wire.Wait).wait, request.app.state
    deadline, first, moving = monotonic() + wait, None, False
    while True:
        with state.store.read() as tx:
            refuse_an_ended_caller(tx)
            operation = tx.operation(id)
            if not (operation and sees(operation, tx.machine(operation.machine_id))):
                raise ApiError(Http.NOT_FOUND, f"no operation {id}")
            seen = operation.state, operation.phase
            first = first or seen
            # An end answers at once; a change, once it has been still for a poll.
            ended = operation.state in ENDED or seen != first and not moving
            if ended or monotonic() >= deadline:
                return JSONResponse(wire.operation(state, tx, operation))
        moving = await state.store.moves(id, WAIT_POLL_SECONDS)


async def list_operations(request: Request) -> Response:
    asked, state = wire.query(request, wire.OperationPage), request.app.state
    with state.store.read() as tx:
        machine = asked.machineId and find(tx, asked.machineId).id
        before = after(tx, "operations", asked.cursor)
        rows = tx.operation_page(
            machine, asked.state, before, asked.limit + 1, owned_by()
        )
        show = partial(wire.operation, state, tx)
        return page(tx, "operations", rows, asked.limit, show)


ROUTES = (
    ("GET", "/healthz", healthz),
    ("POST", "/v1/admin/pair", make_code),
    ("POST", "/v1/pair", pair),
    ("POST", "/v1/session", open_session),
    ("GET", "/", dashboard),
    ("GET", "/m/{id}", machine_page),
    ("GET", "/m/{id}/screen", screen_page),
    ("GET", "/web/{name}", script),
    ("POST", "/v1/admin/tokens", create_token),
    ("GET", "/v1/admin/tokens", list_tokens),
    ("DELETE", "/v1/admin/tokens/{id}", revoke_token),
    ("GET", "/v1/host", get_host),
    ("GET", "/v1/pool", get_pool),
    ("GET", "/metrics", get_metrics),
    ("GET", "/v1/machines/{id}/metrics", machine_metrics),
    ("GET", "/v1/machines/{id}/egress", machine_egress),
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
    ("POST", "/v1/machines/{id}/fork", fork_machine),
    ("PUT", "/v1/machines/{id}/activity-leases/{leaseId}", hold_lease),
    ("DELETE", "/v1/machines/{id}/activity-leases/{leaseId}", release_lease),
    ("POST", "/v1/machines/{id}/exec", exec_machine),
    ("GET", "/v1/machines/{id}/files", get_files),
    ("PUT", "/v1/machines/{id}/files", put_file),
    ("GET", "/v1/machines/{id}/files/content", read_content),
    ("POST", "/v1/machines/{id}/access", ask_access),
    ("POST", "/v1/machines/{id}/desktop", desktop),
    ("GET", "/v1/machines/{id}/desktop/screenshot", screenshot),
    ("POST", "/v1/machines/{id}/desktop/actions", desktop_action),
    ("POST", "/v1/machines/{id}/desktop/view", mint),
    ("GET", "/v1/machines/{id}/browser/snapshot", browser_snapshot),
    ("POST", "/v1/machines/{id}/browser/actions", browser_action),
    ("POST", "/v1/machines/{id}/snapshots", save_snapshot),
    ("GET", "/v1/snapshots", list_snapshots),
    ("GET", "/v1/snapshots/{id}", get_snapshot),
    ("DELETE", "/v1/snapshots/{id}", delete_snapshot),
    ("PUT", "/v1/secrets/{name}", put_secret),
    ("GET", "/v1/secrets", list_secrets),
    ("DELETE", "/v1/secrets/{name}", delete_secret),
    ("GET", "/v1/audit", list_audit),
)
