"""Reduce requests and runtime observations to durable state changes."""

from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import NamedTuple

from hostbox.domain import types
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.errors import HttpErrorCode as Http
from hostbox.domain.errors import MachineErrorCode as MachineError
from hostbox.domain.errors import OperationErrorCode as OpError
from hostbox.domain.types import TRANSITIONAL_STATES, IdleAction, Machine, Operation
from hostbox.domain.types import DesiredState as Want
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationTrigger as Trigger
from hostbox.domain.types import OperationType as Kind

K = StepKind = StrEnum(
    "StepKind",
    "MAKE_DISK COMMIT_CREATED CREATE_FAIL ACQUIRE_SLOT LAUNCH COMMIT_RUNNING GIVE_UP "
    "SNAP_IMAGE SUSPEND_FAIL DESTROY DROP_IMAGE COMMIT_STOPPED COMMIT_SUSPENDED "
    "REMOVE_DISK COMMIT_DELETED",
)
SnapshotStep = StrEnum("SnapshotStep", "SAVE FAIL")
EgressStep = StrEnum("EgressStep", "SEND FAIL")
HOLD_STILL = (Kind.SNAPSHOT, Kind.UPDATE_EGRESS)
LANDS_IN = {
    K.COMMIT_CREATED: S.STOPPED, K.CREATE_FAIL: S.ERROR,
    K.COMMIT_RUNNING: S.RUNNING, K.GIVE_UP: S.STOPPING, K.SUSPEND_FAIL: S.STOPPING,
    K.COMMIT_STOPPED: S.STOPPED, K.COMMIT_SUSPENDED: S.SUSPENDED,
    K.COMMIT_DELETED: S.DELETED,
}  # fmt: skip
FAILURES = {
    S.CREATING: (OpError.DISK_FAILED, MachineError.DISK_MISSING),
    S.STARTING: (OpError.START_FAILED, MachineError.START_FAILED),
    S.RESUMING: (OpError.RESUME_FAILED, MachineError.RESUME_FAILED),
    S.SUSPENDING: (OpError.SUSPEND_FAILED, MachineError.SUSPEND_FAILED),
}
KEPT = "Its disk was kept; whatever was running in it was lost."
SAYS = {
    MachineError.INSTANCE_LOST: f"The machine stopped without being asked. {KEPT}",
    MachineError.OOM_KILLED: f"The machine ran out of memory and stopped. {KEPT}",
    MachineError.START_FAILED: (
        "The start gave up, and the machine stayed stopped. Its disk was kept."
    ),
    MachineError.RESUME_FAILED: f"The resume gave up, and the machine stopped. {KEPT}",
    MachineError.SUSPEND_FAILED: (
        f"Saving its memory failed, so the machine stopped instead. {KEPT}"
    ),
    MachineError.DISK_MISSING: (
        "Its disk cannot be found. On Docker, the likely cause is another tool "
        "removing unused Docker volumes. It comes back by itself if the disk is seen "
        "again; if not, delete the machine, or make it again from a snapshot."
    ),
    MachineError.IMAGE_MISSING: (
        f"Its saved memory is gone or cannot be resumed, and is removed. {KEPT} "
        "A start boots it afresh."
    ),
    MachineError.DISK_OVER_LIMIT: (
        "Its files take more room than its disk size allows. It keeps running."
    ),
}
LOST_WITH_HOST = (
    f"Every running machine on this host stopped at once, as when the host "
    f"restarts. {KEPT}"
)
LOST_ALONE = f"The machine stopped on its own while the host kept running. {KEPT}"
RULES = {
    Kind.CREATE: ({S.CREATING}, S.CREATING, None),
    Kind.START: ({S.STOPPED}, S.STARTING, Want.RUNNING),
    Kind.STOP: ({S.RUNNING}, S.STOPPING, Want.STOPPED),
    Kind.SUSPEND: ({S.RUNNING}, S.SUSPENDING, Want.SUSPENDED),
    Kind.RESUME: ({S.SUSPENDED}, S.RESUMING, Want.RUNNING),
    Kind.DELETE: (set(S) - {S.DELETING, S.DELETED}, S.DELETING, Want.DELETED),
    Kind.SNAPSHOT: ({S.STOPPED}, S.STOPPED, Want.STOPPED),
    Kind.UPDATE_EGRESS: ({S.RUNNING}, S.RUNNING, None),
}
NOTHING_TO_DO = {
    (Kind.START, S.RUNNING), (Kind.STOP, S.STOPPED), (Kind.SUSPEND, S.SUSPENDED),
    (Kind.RESUME, S.RUNNING), (Kind.DELETE, S.DELETING),
}  # fmt: skip
AUTO_STOPS = (Trigger.IDLE, Trigger.MAX_RUN)
WITHDRAWN_BY = {S.STARTING: Kind.STOP, S.RESUMING: Kind.SUSPEND}
REFUSALS = {
    (Kind.RESUME, S.STOPPED): Http.MACHINE_NOT_RUNNING,
    (Kind.DELETE, S.DELETED): Http.NOT_FOUND,
}


class Step(NamedTuple):
    kind: StepKind | SnapshotStep | EgressStep
    machine: Machine
    operation: Operation


class Observed(NamedTuple):
    at: datetime
    disk: bool
    image: bool
    instance: types.InstanceId | None
    ready: bool
    gave_up: bool
    drained: bool = False
    reason: str | None = None
    host_failed: bool = False  # this observation met a listing the engine gave in part


def snapshot_of(operation: Operation) -> types.SnapshotId:
    """The two share their ULID, so neither needs a column to find the other."""
    return types.SnapshotId(f"sn_{operation.id.removeprefix('op_')}")


def request(
    machine: Machine, kind: Kind, capabilities: Capabilities, *,
    operation_id: types.OperationId, now: datetime,
    trigger: Trigger = Trigger.API, grace_seconds: int | None = None,
) -> tuple[Machine, Operation] | Machine | Http:  # fmt: skip
    """A lone Machine means the request is already satisfied."""
    idles_to_suspend = kind is Kind.CREATE and machine.idle_action is IdleAction.SUSPEND
    if (kind is Kind.SUSPEND or idles_to_suspend) and not capabilities.suspend:
        return Http.UNSUPPORTED_ON_RUNTIME
    if (kind, machine.state) in NOTHING_TO_DO:
        return machine
    if refusal := REFUSALS.get((kind, machine.state)):
        return refusal
    if kind is Kind.SNAPSHOT and machine.state is not S.STOPPED:
        return Http.MACHINE_NOT_STOPPED
    sources, to, want = RULES[kind]
    if (machine.revision == 0) != (kind is Kind.CREATE) or machine.state not in sources:
        return Http.OPERATION_CONFLICT
    row = replace(
        machine, state=to, desired_state=want or machine.desired_state,
        revision=machine.revision + 1, updated_at=now,
        auto_stopped_at=now if trigger in AUTO_STOPS else machine.auto_stopped_at,
    )  # fmt: skip
    return row, Operation(
        id=operation_id, machine_id=machine.id, type=kind, state=OpState.QUEUED,
        phase=None, trigger=trigger, priority=machine.priority, enqueued_at=now,
        grace_seconds=grace_seconds, error_code=None, error_message=None,
        created_at=now, updated_at=now,
    )  # fmt: skip


def withdraw(
    machine: Machine, *, operation_id: types.OperationId, now: datetime
) -> tuple[Machine, Operation] | None:
    """A start or resume still waiting for a slot gives way to the operation that
    rests the machine where it was. The store supersedes the one that waited."""
    kind = WITHDRAWN_BY.get(machine.state)
    if kind is None or machine.instance_id:
        return None
    _, to, want = RULES[kind]
    row = replace(
        machine, state=to, desired_state=want, revision=machine.revision + 1,
        updated_at=now,
    )  # fmt: skip
    return row, Operation(
        id=operation_id, machine_id=machine.id, type=kind, state=OpState.QUEUED,
        phase=None, trigger=Trigger.API, priority=machine.priority, enqueued_at=now,
        grace_seconds=None, error_code=None, error_message=None,
        created_at=now, updated_at=now,
    )  # fmt: skip


def with_error(machine: Machine, code: MachineError | None, at: datetime,
               message: str | None = None) -> Machine:
    said = message or (SAYS[code] if code else None)
    return replace(machine, last_error_code=code, last_error_message=said,
                   last_error_at=at if code else None, updated_at=at)


def repaired(machine: Machine, to: S, code: MachineError, at: datetime,
             message: str | None = None) -> Machine:
    """Where the reconciler rests a machine. Nothing starts it again by itself."""
    return replace(
        with_error(machine, code, at, message), state=to, desired_state=Want.STOPPED,
    )  # fmt: skip


KEEPS_ITS_IMAGE = (S.SUSPENDING, S.SUSPENDED, S.RESUMING)


def keeps_its_image(machine: Machine) -> bool:
    """A disk not listed can come back, and the memory saved with it still fits it."""
    lost = machine.last_error_code is MachineError.DISK_MISSING
    return machine.state in KEEPS_ITS_IMAGE or machine.state is S.ERROR and lost


def disk_found(machine: Machine, at: datetime, image: str | None) -> Machine:
    """A machine in error whose disk is listed again. It rests, and does not start:
    suspended if the memory image of its last run is there too, else stopped."""
    run = machine.run_started_at
    kept = run is not None and image == run.isoformat()
    to, want = (S.SUSPENDED, Want.SUSPENDED) if kept else (S.STOPPED, Want.STOPPED)
    return replace(
        machine, state=to, desired_state=want, last_error_code=None,
        last_error_message=None, last_error_at=None, updated_at=at,
    )  # fmt: skip


def overrides(kind: Kind, active: Kind | None) -> bool:
    """A delete replaces any active operation, and a stop an egress change."""
    stop_over_egress = kind is Kind.STOP and active is Kind.UPDATE_EGRESS
    return active is None or kind is Kind.DELETE or stop_over_egress


def supersede(operation: Operation, by: Kind, now: datetime) -> Operation:
    return replace(
        operation, state=OpState.FAILED, error_code=OpError.SUPERSEDED,
        error_message=f"a {by} replaced this operation", updated_at=now,
    )  # fmt: skip


def _decide(machine: Machine, seen: Observed) -> StepKind | None:
    alive = seen.instance is not None
    match machine.state:
        case S.CREATING if seen.gave_up and not seen.disk:
            return K.CREATE_FAIL
        case S.CREATING:
            return K.COMMIT_CREATED if seen.disk else K.MAKE_DISK
        case S.STARTING | S.RESUMING if seen.ready and not seen.image:
            return K.COMMIT_RUNNING
        case S.STARTING | S.RESUMING if seen.gave_up:
            return K.GIVE_UP
        case S.RESUMING if not (alive or seen.image):
            return K.GIVE_UP
        case S.STARTING | S.RESUMING:
            return K.LAUNCH if machine.instance_id else K.ACQUIRE_SLOT
        case S.SUSPENDING if seen.image:
            return K.DESTROY if alive else K.COMMIT_SUSPENDED
        case S.SUSPENDING:
            return K.SNAP_IMAGE if alive and not seen.gave_up else K.SUSPEND_FAIL
        case S.STOPPING | S.DELETING if alive:
            return K.DESTROY
        case S.STOPPING | S.DELETING if seen.image:
            return K.DROP_IMAGE
        case S.STOPPING:
            return K.COMMIT_STOPPED
        case S.DELETING:
            return K.REMOVE_DISK if seen.disk else K.COMMIT_DELETED


def _commit(kind: StepKind, machine: Machine, op: Operation, seen: Observed) -> Step:
    to = LANDS_IN[kind]
    if (
        kind is K.COMMIT_CREATED
        and machine.desired_state is Want.RUNNING
        and not seen.gave_up
    ):
        to = S.STARTING
    code = op.error_code
    created = kind is K.COMMIT_CREATED and seen.gave_up
    if created or kind in (K.CREATE_FAIL, K.GIVE_UP, K.SUSPEND_FAIL):
        code, reason = FAILURES[S.STARTING if created else machine.state]
        if machine.state is S.RESUMING and not (seen.image or seen.instance):
            reason = MachineError.IMAGE_MISSING
        said = seen.reason
        if not seen.disk:  # Never made, or gone: nothing may say it was kept.
            said = said or "The machine's disk was not found."
        elif said and reason is not MachineError.DISK_MISSING:
            said = f"{SAYS[reason]} Cause: {said}"
        machine = with_error(machine, reason, seen.at, said)
        if seen.host_failed and seen.gave_up:
            code = OpError.HOST_UNAVAILABLE
    if seen.drained:
        code = OpError.HOST_UNAVAILABLE
    row = replace(
        machine, state=to, revision=machine.revision + 1, updated_at=seen.at,
        instance_id=machine.instance_id if to in (S.RUNNING, S.STOPPING) else None,
        ready_at=seen.at if to is S.RUNNING else machine.ready_at,
    )  # fmt: skip
    op = replace(op, error_code=code, updated_at=seen.at)
    if to not in TRANSITIONAL_STATES:
        op = replace(op, state=OpState.FAILED if code else OpState.SUCCEEDED)
    return Step(kind, row, op)


def _snapshot_step(machine: Machine, op: Operation, seen: Observed) -> Step:
    """The model has no snapshot: the machine rests in stopped all the way through."""
    if seen.disk and not seen.gave_up:
        return Step(SnapshotStep.SAVE, machine, op)
    code = OpError.DISK_FAILED
    ended = replace(op, state=OpState.FAILED, error_code=code, updated_at=seen.at)
    return Step(SnapshotStep.FAIL, machine, ended)


def _egress_step(machine: Machine, op: Operation, seen: Observed) -> Step:
    """The machine runs all the way through. One that stops first keeps the hosts
    for its next start."""
    if machine.state is S.RUNNING and seen.ready and not seen.gave_up:
        return Step(EgressStep.SEND, machine, op)
    code = OpError.EGRESS_FAILED
    ended = replace(op, state=OpState.FAILED, error_code=code, updated_at=seen.at)
    return Step(EgressStep.FAIL, machine, ended)


def next_step(machine: Machine, operation: Operation, seen: Observed) -> Step | None:
    if operation.type is Kind.SNAPSHOT:
        return _snapshot_step(machine, operation, seen)
    if operation.type is Kind.UPDATE_EGRESS:
        return _egress_step(machine, operation, seen)
    kind = _decide(machine, seen)
    if kind is None:
        return None
    if kind in LANDS_IN:
        return _commit(kind, machine, operation, seen)
    return Step(kind, machine, operation)


def granted(machine: Machine, at: datetime) -> Machine:
    """A start's run begins at its grant. A resume continues the run it saved."""
    run = at if machine.state is S.STARTING else machine.run_started_at
    return replace(machine, run_started_at=run, updated_at=at)
