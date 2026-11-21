import re
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace

from hypothesis import settings, stateful
from hypothesis import strategies as st

from hostbox.domain.capabilities import Capabilities
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.lifecycle import (
    HOLD_STILL,
    Observed,
    granted,
    next_step,
    repaired,
    request,
    withdraw,
)
from hostbox.domain.lifecycle import StepKind as K
from hostbox.domain.types import TRANSITIONAL_STATES, DesiredState, Machine
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationTrigger as Trigger
from hostbox.domain.types import OperationType as T

MODEL = (Path(__file__).parents[2] / "docs/spec/lifecycle/Lifecycle.tla").read_text()
EPOCH = datetime(2026, 11, 5, tzinfo=UTC)
CAPACITY = 1
NAMES = st.sampled_from(["m1", "m2"])


def proposal(name):
    want = DesiredState.RUNNING if name == "m1" else DesiredState.STOPPED
    return Machine(**{field.name: None for field in fields(Machine)} | {
        "id": name, "state": S.CREATING, "revision": 0, "desired_state": want,
    })  # fmt: skip


class Walk(stateful.RuleBasedStateMachine):
    emitted = set()

    @stateful.initialize(suspend=st.booleans())
    def boot(self, suspend):
        self.caps = Capabilities(suspend, False, False, False, 0)
        self.ticks = count(1)
        self.rows, self.ops, self.watch = {}, {}, {}
        self.guests, self.images, self.disks = {}, {}, set()
        for name in ("m1", "m2"):
            self.ask(name, T.CREATE)
            [self.drive(name) for _ in range(5)]

    def now(self):
        return EPOCH + timedelta(seconds=next(self.ticks))

    def slots(self):
        return {n: r.instance_id for n, r in self.rows.items() if r.instance_id}

    def ask(self, name, kind, read=None, trigger=Trigger.API):
        machine = read or self.rows.get(name, proposal(name))
        if kind is T.CREATE and machine.state is S.DELETED:
            machine = proposal(name)
            self.watch.pop(name, None)
        answer = request(
            machine, kind, self.caps, operation_id="op", now=self.now(), trigger=trigger
        )
        if isinstance(answer, tuple):
            assert kind is T.DELETE or name not in self.ops
            self.rows[name], self.ops[name] = answer

    def ensure_instance(self, machine, stops_after):
        name, restore = machine.id, machine.state is S.RESUMING
        if name not in self.guests:
            if restore and name not in self.images:
                return
            self.guests[name] = SimpleNamespace(
                id=machine.instance_id, run=machine.run_started_at, paused=restore
            )
        assert self.guests[name].id == machine.instance_id, "I1"
        assert machine.run_started_at, "I7"
        if stops_after == "load":
            return
        if restore:
            self.images.pop(name, None)
        if stops_after != "removal":
            self.guests[name].paused = False
            assert name not in self.images, "I13"

    def drive(self, name, lands=True, stops_after=None, gave_up=False):
        if name not in self.ops:
            return
        guest = self.guests.get(name)
        seen = Observed(
            at=self.now(), disk=name in self.disks, image=name in self.images,
            instance=guest and guest.id, ready=bool(guest) and not guest.paused,
            gave_up=gave_up,
        )  # fmt: skip
        before = self.rows[name]
        kind, machine, operation = next_step(before, self.ops[name], seen)
        Walk.emitted.add(kind)
        self.ops[name] = operation
        if kind is K.ACQUIRE_SLOT:
            if len(self.slots()) >= CAPACITY:
                return
            machine = replace(
                granted(machine, seen.at), revision=before.revision + 1,
                instance_id=f"i_{next(self.ticks)}",
            )  # fmt: skip
        assert machine == before or machine.revision > before.revision, "I11"
        self.rows[name] = machine
        if operation.state in (OpState.SUCCEEDED, OpState.FAILED):
            assert (operation.state is OpState.FAILED) == bool(operation.error_code)
            del self.ops[name]
        elif lands:
            {
                K.MAKE_DISK: lambda: self.disks.add(name),
                K.LAUNCH: lambda: self.ensure_instance(machine, stops_after),
                K.SNAP_IMAGE: lambda: self.images.update({name: guest.run}),
                K.DESTROY: lambda: self.guests.pop(name),
                K.DROP_IMAGE: lambda: self.images.pop(name),
                K.REMOVE_DISK: lambda: self.disks.remove(name),
            }.get(kind, lambda: None)()

    @stateful.rule(
        name=NAMES, kind=st.sampled_from(sorted(set(T) - set(HOLD_STILL))),
        steps=st.integers(0, 3), lands=st.booleans(),
        stops_after=st.sampled_from(["load", "removal", None]),
        gave_up=st.sampled_from([False, False, False, True]),
    )  # fmt: skip
    def act_then_crash(self, name, kind, steps, lands, stops_after, gave_up):
        self.ask(name, kind)
        for _ in range(steps):
            self.drive(name, stops_after=stops_after)
        self.drive(name, lands, stops_after, gave_up)

    @stateful.rule(name=NAMES)
    def withdraw_a_wait(self, name):
        read = self.rows.get(name)
        if read and (answer := withdraw(read, operation_id="op", now=self.now())):
            Walk.emitted.add("withdraw")
            self.rows[name], self.ops[name] = answer

    @stateful.rule(name=NAMES)
    def reaper_look(self, name):
        self.watch[name] = self.rows.get(name)

    @stateful.rule(name=NAMES)
    def reaper_act(self, name):
        read = self.watch.pop(name, None)
        if read and read.revision == self.rows[name].revision:
            assert read == self.rows[name], "I11"
            self.ask(name, T.STOP, read, Trigger.IDLE)

    @stateful.rule()
    def host_reboot(self):
        self.guests.clear()

    @stateful.rule(name=NAMES, start_again=st.booleans())
    def reconcile_lost(self, name, start_again):
        """ReconcileLost, then the start a machine set to start on boot gets."""
        read = self.rows.get(name)
        if not read or read.state is not S.RUNNING or name in self.ops:
            return
        if name in self.guests:
            return
        self.rows[name] = replace(
            repaired(read, S.STOPPED, Why.INSTANCE_LOST, self.now()),
            revision=read.revision + 1, instance_id=None,
        )  # fmt: skip
        if start_again:
            self.ask(name, T.START, trigger=Trigger.RECONCILER)

    @stateful.invariant()
    def rules_hold(self):
        slots = self.slots()
        assert len(slots) <= CAPACITY, "I2"
        assert all(slots.get(n) == g.id for n, g in self.guests.items()), "I3"
        assert len(set(slots.values())) == len(slots), "I4"
        rest = {S.STOPPED, S.SUSPENDED, S.ERROR, S.DELETED, S.CREATING}
        for name, machine in self.rows.items():
            state, image, disk = machine.state, name in self.images, name in self.disks
            assert state not in rest or name not in slots, "I5"
            assert (state in TRANSITIONAL_STATES) == (name in self.ops), "I6"
            if state is S.SUSPENDED:
                assert disk and self.images.get(name, 0) == machine.run_started_at, "I7"
            assert state not in {S.STOPPED, S.STARTING} or (disk and not image), "I8"
            assert state not in {S.RUNNING, S.STOPPING, S.SUSPENDING} or disk, "I9"
            assert state is not S.RUNNING or not image, "I13"
            gone = not (disk or image or name in slots or name in self.guests)
            assert state is not S.DELETED or gone, "I10"
            held = state in {S.SUSPENDING, S.SUSPENDED, S.RESUMING} or image
            assert self.caps.suspend or not held, "I12"

    def teardown(self):
        for name in list(self.rows):
            self.ask(name, T.DELETE)
            for _ in range(8):
                self.drive(name)
            assert self.rows[name].state is S.DELETED


CI = settings(max_examples=900, stateful_step_count=90, deadline=None, derandomize=True)
OUTSIDE_THE_REDUCER = {
    "ReconcileLost", "ReaperLook", "ReaperAct", "ApiCrash", "HostReboot", "KillOrphan",
    "LaunchUnreserved", "RecordSlot", "Done",
}  # fmt: skip


def test_random_walk_keeps_invariants():
    stateful.run_state_machine_as_test(Walk, settings=CI)


def test_every_model_action_has_a_step():
    body = MODEL.split("\nNext ==")[1].split("\nSpec ==")[0]
    actions = set(re.findall(r"\\/ (\w+)", body)) - OUTSIDE_THE_REDUCER
    requests = {action for action in actions if action.startswith("Req")}
    assert {T(action[3:].lower()) for action in requests} == set(T) - set(HOLD_STILL)
    snake = {re.sub(r"(?<!^)([A-Z])", r"_\1", a).lower() for a in actions - requests}
    assert snake - {"unpause"} == set(K) | {"withdraw"}
    stateful.run_state_machine_as_test(Walk, settings=settings(CI, max_examples=300))
    assert Walk.emitted == set(K) | {"withdraw"}


def test_create_that_gives_up_after_its_disk_exists_stops_and_can_start_again():
    caps = Capabilities(True, False, False, False, 0)
    row, op = request(
        proposal("m1"), T.CREATE, caps, operation_id="o_1", now=EPOCH
    )  # fmt: skip
    seen = Observed(
        disk=True, image=False, instance=None, ready=False, at=EPOCH, gave_up=True
    )
    step = next_step(row, op, seen)
    assert step.machine.state is S.STOPPED
    assert step.operation.state is OpState.FAILED
    assert step.operation.error_code is not None
    assert isinstance(
        request(step.machine, T.START, caps, operation_id="o_2", now=EPOCH), tuple
    )


def test_a_start_that_gives_up_with_no_disk_seen_does_not_say_it_was_kept():
    caps = Capabilities(True, False, False, False, 0)
    row, op = request(
        proposal("m1"), T.CREATE, caps, operation_id="o_1", now=EPOCH
    )  # fmt: skip
    made = Observed(
        disk=True, image=False, instance=None, ready=False, at=EPOCH, gave_up=True
    )
    stopped = next_step(row, op, made).machine
    row, op = request(stopped, T.START, caps, operation_id="o_2", now=EPOCH)
    for reason in ("the machine disk is missing", None):
        gone = made._replace(disk=False, reason=reason)
        message = next_step(row, op, gone).machine.last_error_message
        assert "kept" not in message and (reason or "not found") in message
    kept = next_step(row, op, made._replace(reason="x")).machine
    assert "was kept" in kept.last_error_message
