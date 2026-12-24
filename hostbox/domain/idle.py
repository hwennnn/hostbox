"""Decide when inactivity or a deadline calls for a lifecycle action."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from hostbox.domain.lifecycle import overrides
from hostbox.domain.types import DesiredState, IdleAction, Machine
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationTrigger as Trigger
from hostbox.domain.types import OperationType as Kind

STOP_GRACE_SECONDS = 10


@dataclass(frozen=True, slots=True, kw_only=True)
class Signals:
    active: Kind | None = None
    lease_ends: datetime | None = None
    draining: bool = False


def quiet_since(machine: Machine, signals: Signals) -> datetime:
    """A run that began after the last activity starts its own idle period."""
    marks = machine.last_activity_at, machine.ready_at, signals.lease_ends
    return max(mark for mark in marks if mark)


def _ends(machine: Machine, signals: Signals) -> list[tuple[datetime, Kind, Trigger]]:
    """When the run would end by itself, by the rules in the order they are checked."""
    ends, limit = [], machine.max_run_minutes
    if limit != -1:
        ends.append((machine.run_started_at + timedelta(minutes=limit),
                     Kind.STOP, Trigger.MAX_RUN))  # fmt: skip
    if machine.idle_action is not IdleAction.NONE:
        quiet = quiet_since(machine, signals)
        ends.append((quiet + timedelta(seconds=machine.idle_after_seconds),
                     Kind(machine.idle_action), Trigger.IDLE))  # fmt: skip
    return ends


def run_ends_at(machine: Machine, now: datetime, signals: Signals) -> datetime | None:
    """The first moment decide ends a running machine, if nothing else happens."""
    if machine.state is not S.RUNNING or signals.active:
        return None
    if signals.draining or machine.desired_state is DesiredState.STOPPED:
        return now
    marks = [at for at, _, _ in _ends(machine, signals)]
    return min([*marks, *filter(None, [machine.delete_at])], default=None)


def decide(
    machine: Machine, now: datetime, signals: Signals
) -> tuple[Kind, Trigger] | None:
    if machine.state in (S.DELETING, S.DELETED):
        return None
    if machine.delete_at and now >= machine.delete_at:
        return Kind.DELETE, Trigger.DELETE_AT
    if machine.state is not S.RUNNING or not overrides(Kind.STOP, signals.active):
        return None
    if signals.draining:
        return Kind.STOP, Trigger.SHUTDOWN
    if machine.desired_state is DesiredState.STOPPED:
        return Kind.STOP, Trigger.API
    for at, kind, trigger in _ends(machine, signals):
        if now >= at:
            return (kind, trigger) if overrides(kind, signals.active) else None
    return None
