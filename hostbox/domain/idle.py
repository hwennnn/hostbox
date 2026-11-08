from dataclasses import dataclass
from datetime import datetime, timedelta

from hostbox.domain.types import DesiredState, IdleAction, Machine
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationTrigger as Trigger
from hostbox.domain.types import OperationType as Kind

STOP_GRACE_SECONDS = 10


@dataclass(frozen=True, slots=True, kw_only=True)
class Signals:
    active: bool = False
    lease_ends: datetime | None = None
    draining: bool = False


def _quiet_since(machine: Machine, signals: Signals) -> datetime:
    """A run that began after the last activity starts its own idle period."""
    marks = machine.last_activity_at, machine.ready_at, signals.lease_ends
    return max(mark for mark in marks if mark)


def decide(
    machine: Machine, now: datetime, signals: Signals
) -> tuple[Kind, Trigger] | None:
    if machine.state in (S.DELETING, S.DELETED):
        return None
    if machine.delete_at and now >= machine.delete_at:
        return Kind.DELETE, Trigger.DELETE_AT
    if machine.state is not S.RUNNING or signals.active:
        return None
    if signals.draining:
        return Kind.STOP, Trigger.SHUTDOWN
    if machine.desired_state is DesiredState.STOPPED:
        return Kind.STOP, Trigger.API
    limit = machine.max_run_minutes
    if limit != -1 and now - machine.run_started_at >= timedelta(minutes=limit):
        return Kind.STOP, Trigger.MAX_RUN
    if machine.idle_action is IdleAction.NONE:
        return None
    quiet_for = now - _quiet_since(machine, signals)
    if quiet_for >= timedelta(seconds=machine.idle_after_seconds):
        return Kind(machine.idle_action), Trigger.IDLE
    return None
