from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta

import pytest

from hostbox.domain.idle import Signals, decide
from hostbox.domain.types import DesiredState, IdleAction, Machine
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationTrigger as Why
from hostbox.domain.types import OperationType as Kind

START = datetime(2026, 11, 6, tzinfo=UTC)
RUNNING = Machine(**dict.fromkeys(f.name for f in fields(Machine)) | dict(
    state=S.RUNNING, idle_action=IdleAction.STOP, idle_after_seconds=60,
    max_run_minutes=480, last_activity_at=START, ready_at=START, run_started_at=START,
))  # fmt: skip
QUIET = Signals()


def later(**since):
    return START + timedelta(**since)


def test_stops_only_once_the_whole_idle_period_has_passed():
    assert decide(RUNNING, later(seconds=59), QUIET) is None
    assert decide(RUNNING, later(seconds=60), QUIET) == (Kind.STOP, Why.IDLE)


def test_idle_action_chooses_the_operation():
    suspends = replace(RUNNING, idle_action=IdleAction.SUSPEND)
    assert decide(suspends, later(hours=1), QUIET) == (Kind.SUSPEND, Why.IDLE)
    never = replace(RUNNING, idle_action=IdleAction.NONE)
    assert decide(never, later(hours=1), QUIET) is None


def test_a_machine_that_waited_in_the_queue_gets_its_whole_idle_period():
    waited = replace(RUNNING, ready_at=later(hours=5))
    assert decide(waited, later(hours=5, seconds=59), QUIET) is None


def test_a_running_machine_meant_to_be_stopped_stops_without_waiting_to_idle():
    meant = replace(RUNNING, desired_state=DesiredState.STOPPED)
    assert decide(meant, START, QUIET) == (Kind.STOP, Why.API)
    assert decide(replace(meant, state=S.STARTING), START, QUIET) is None
    assert decide(meant, START, Signals(active=Kind.START)) is None


def test_activity_restarts_the_idle_period():
    touched = replace(RUNNING, last_activity_at=later(hours=1))
    assert decide(touched, later(hours=1, seconds=59), QUIET) is None


def test_an_unexpired_lease_holds_and_an_expired_one_counts_from_its_end():
    leased = Signals(lease_ends=later(hours=2))
    assert decide(RUNNING, later(hours=1, minutes=59), leased) is None
    assert decide(RUNNING, later(hours=2, seconds=59), leased) is None
    assert decide(RUNNING, later(hours=2, seconds=60), leased) == (Kind.STOP, Why.IDLE)


def test_an_active_operation_blocks_both_stops():
    busy = Signals(active=Kind.START)
    assert decide(RUNNING, later(hours=9), busy) is None


def test_an_egress_change_gives_way_to_every_stop_but_not_to_a_suspend():
    changing = Signals(active=Kind.UPDATE_EGRESS)
    assert decide(RUNNING, later(seconds=60), changing) == (Kind.STOP, Why.IDLE)
    assert decide(RUNNING, later(minutes=480), changing) == (Kind.STOP, Why.MAX_RUN)
    draining = Signals(active=Kind.UPDATE_EGRESS, draining=True)
    assert decide(RUNNING, START, draining) == (Kind.STOP, Why.SHUTDOWN)
    suspends = replace(RUNNING, idle_action=IdleAction.SUSPEND, max_run_minutes=-1)
    assert decide(suspends, later(hours=1), changing) is None


def test_maximum_runtime_stops_through_a_lease():
    leased = Signals(lease_ends=later(hours=20))
    assert decide(RUNNING, later(minutes=479), leased) is None
    assert decide(RUNNING, later(minutes=480), leased) == (Kind.STOP, Why.MAX_RUN)


def test_minus_one_is_no_maximum_runtime():
    unlimited = replace(RUNNING, max_run_minutes=-1, idle_action=IdleAction.NONE)
    assert decide(unlimited, later(days=400), QUIET) is None


@pytest.mark.parametrize("state", sorted(set(S) - {S.DELETING, S.DELETED}))
def test_the_deadline_applies_in_every_state_with_something_left(state):
    due = replace(RUNNING, state=state, delete_at=later(hours=1))
    assert decide(due, later(minutes=59), Signals(active=Kind.START)) != (
        Kind.DELETE, Why.DELETE_AT,
    )  # fmt: skip
    wanted = (Kind.DELETE, Why.DELETE_AT)
    assert decide(due, later(hours=1), Signals(active=Kind.START)) == wanted


@pytest.mark.parametrize("state", [S.DELETING, S.DELETED])
def test_nothing_is_left_to_do_for_a_machine_on_its_way_out(state):
    gone = replace(RUNNING, state=state, delete_at=START)
    assert decide(gone, later(days=1), QUIET) is None


@pytest.mark.parametrize("state", list(S))
def test_nothing_deletes_a_machine_without_a_deadline(state):
    old = replace(RUNNING, state=state)
    decided = decide(old, later(days=36500), Signals(draining=True))
    assert decided is None or decided[0] is not Kind.DELETE


@pytest.mark.parametrize("state", sorted(set(S) - {S.RUNNING}))
def test_only_a_running_machine_is_stopped(state):
    assert decide(replace(RUNNING, state=state), later(days=9), QUIET) is None


def test_a_drain_stops_a_running_machine_at_once():
    assert decide(RUNNING, START, Signals(draining=True)) == (Kind.STOP, Why.SHUTDOWN)
    idle = replace(RUNNING, idle_action=IdleAction.SUSPEND)
    assert decide(idle, later(hours=1), Signals(draining=True))[0] is Kind.STOP
