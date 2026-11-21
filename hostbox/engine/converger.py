import asyncio
import logging
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from hostbox.domain import types as t
from hostbox.domain.admission import Waiting, admit, fits_an_empty_pool
from hostbox.domain.lifecycle import EgressStep as Egress
from hostbox.domain.lifecycle import Observed, Step, granted, next_step, snapshot_of
from hostbox.domain.lifecycle import SnapshotStep as Saving
from hostbox.domain.lifecycle import StepKind as K
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationPhase as Phase
from hostbox.domain.types import OperationState as OpState
from hostbox.engine.metrics import Metrics
from hostbox.engine.orphans import kill_orphan
from hostbox.engine.reasons import clean_reason
from hostbox.runtime import base
from hostbox.store.store import Store

ATTEMPT_SECONDS = 120
BACKOFF_CAP_SECONDS = 30
MILLISECOND = timedelta(milliseconds=1)
KEEPS_ITS_IMAGE = (S.SUSPENDING, S.SUSPENDED, S.RESUMING)
ENDED = (OpState.SUCCEEDED, OpState.FAILED)
ENDS_ONLY = (Egress.FAIL, Saving.FAIL)
PHASES = {
    K.MAKE_DISK: Phase.MAKING_DISK, K.ACQUIRE_SLOT: Phase.WAITING_FOR_SLOT,
    K.LAUNCH: Phase.LAUNCHING, K.SNAP_IMAGE: Phase.SAVING_MEMORY,
    K.DESTROY: Phase.DESTROYING, K.DROP_IMAGE: Phase.DESTROYING,
    K.REMOVE_DISK: Phase.REMOVING_DISK, Saving.SAVE: Phase.COPYING_DISK,
}  # fmt: skip


_SAID = {
    base.DiskMissing: "the machine's disk is missing",
    base.DiskBusy: "the machine's disk is in use",
    base.ImageMissing: "the machine's suspended image is missing",
}


def _said(error: Exception) -> str:
    """hostbox's own words for a failure that carries only an id."""
    if isinstance(error, base.Unsupported):
        return f"this runtime does not support {error.capability}"
    if type(error) in _SAID:
        return _SAID[type(error)]
    return f"{type(error).__name__}: {error}" if str(error) else type(error).__name__


class _Stale(Exception):
    pass


class _Parked(Exception):
    pass


@dataclass
class _Attempt:
    deadline: datetime | None = None
    delay: int = 1

    def gave_up(self, now: datetime) -> bool:
        return self.deadline is not None and now >= self.deadline

    def next_delay(self, now: datetime) -> int:
        delay, self.delay = self.delay, min(self.delay * 2, BACKOFF_CAP_SECONDS)
        self.deadline = self.deadline or now + timedelta(seconds=ATTEMPT_SECONDS)
        return delay


def _assumed(machine: t.Machine, now: datetime) -> Observed:
    """A machine that holds an image and no instance assumes its image, since no
    image reads as image_missing and a suspend that finds none drops to stopping."""
    resting = machine.state is S.SUSPENDING and not machine.instance_id
    image = machine.state is S.RESUMING or resting
    return Observed(now, False, image, machine.instance_id, False, gave_up=False)


def _retire_a_fork(tx, machine: t.Machine, operation: t.Operation) -> bool:
    """A fork's snapshot is named by its id. It goes once it is saved and no create
    from it is left, whichever of the two ends last."""
    saved = operation.type is t.OperationType.SNAPSHOT
    id = snapshot_of(operation) if saved else machine.snapshot_id
    source = operation.state in ENDED and id and tx.snapshot_by_ref(id)
    if not source or source.name != source.id or tx.copying_from(source.id):
        return False
    if source.state is not t.SnapshotState.READY:
        return False
    tx.retire_snapshot(source.id)
    return True


def network(machine: t.Machine) -> base.NetworkSpec:
    if machine.egress_mode is t.EgressMode.ALLOWLIST:
        return base.ProxyOnly(tuple(machine.egress_hosts), tuple(machine.secrets))
    return base.NoNetwork()


class Converger:
    def __init__(
        self, store: Store, runtime: base.Runtime, budget: t.Budget, *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:  # fmt: skip
        self._store = store
        self._runtime = runtime
        self._budget = budget
        self._now = now
        self._sleep = sleep
        self._tasks: dict[t.MachineId, asyncio.Task[None]] = {}
        self._images: dict[t.MachineId, asyncio.Lock] = {}
        self._diagnostics: dict[t.MachineId, tuple[str, str, set[str]]] = {}
        self._image_users: Counter[t.MachineId] = Counter()
        self.draining = False
        self.saving: set[t.SnapshotId] = set()
        self.disk_removed: Callable[[t.MachineId], None] = lambda _: None
        self.snapshot_retired: Callable[[], None] = lambda: None
        self.unwalled: Callable[[], str | None] = lambda: None
        self.metrics = Metrics()

    def kick(self, machine_id: t.MachineId) -> None:
        if machine_id not in self._tasks or self._tasks[machine_id].done():
            task = asyncio.create_task(self._drive(machine_id))
            self._tasks[machine_id] = task
            task.add_done_callback(lambda _: self._forget_task(machine_id, task))

    def _forget_task(self, machine_id: t.MachineId, task: asyncio.Task) -> None:
        if self._tasks.get(machine_id) is task:
            del self._tasks[machine_id]

    def recover(self) -> None:
        with self._store.transaction() as tx:
            for operation in tx.active_operations():
                self.kick(operation.machine_id)

    def drain(self, on: bool) -> None:
        self.draining = on
        self.recover()

    async def settle(self) -> None:
        while running := [x for x in self._tasks.values() if not x.done()]:
            await asyncio.gather(*running)

    def cancel(self) -> None:
        for task in self._tasks.values():
            task.cancel()

    async def _drive(self, machine_id: t.MachineId) -> None:
        attempt, active, reason, causes = _Attempt(), None, None, set()
        while True:
            with self._store.transaction() as tx:
                machine = tx.machine(machine_id)
                operation = tx.active_operation(machine_id)
            if operation is None:
                self._diagnostics.pop(machine_id, None)
                return
            if operation.id != active:
                attempt, active = _Attempt(), operation.id
                prior, reason, causes = self._diagnostics.get(
                    machine_id, (None, None, set())
                )
                if prior != active:
                    reason, causes = None, set()
            now = self._now()
            listing_error = None
            try:
                async with self._image(machine_id):
                    seen, listed = await self._observe(machine, now), True
            except Exception as error:
                listing_error = error
                seen, listed = _assumed(machine, now), False
            drained = self._drained(machine)
            gave_up = attempt.gave_up(now) or self._never_fits(machine) or drained
            starting = operation.type in (t.OperationType.CREATE, t.OperationType.START)
            why = reason or ("runtime did not become ready" if starting else None)
            if self._never_fits(machine):
                why = "machine no longer fits the pool"
            if drained:
                why = "host is draining"
            seen = seen._replace(gave_up=gave_up, drained=drained, reason=why)
            step = next_step(machine, operation, seen)
            if step is None:
                return
            failing = (step.operation.error_code and not operation.error_code
                       and (reason is not None or starting))
            if failing:
                step = step._replace(
                    operation=replace(step.operation, error_message=why),
                )
            try:
                blind = not listed and not (step.kind in ENDS_ONLY and gave_up)
                if not blind or step.machine.state not in t.RESTING_STATES:
                    await self._perform(machine, seen, step)
                    if failing:
                        logging.warning("%s gave up: %s", operation.id, why)
                if blind:
                    raise listing_error
                attempt = _Attempt()
            except _Stale:
                pass
            except _Parked:
                return
            except Exception as error:
                with self._store.transaction() as tx:
                    values = [s.value for s in tx.secrets()]
                said = getattr(error, "reason", None) or _said(error)
                reason = clean_reason(said or type(error).__name__, values)
                if reason not in causes:
                    logging.warning("%s runtime failure: %s", operation.id,
                                    clean_reason(str(error), values))
                    causes.add(reason)
                self._diagnostics[machine_id] = (active, reason, causes)
                if isinstance(error, (base.DiskMissing, base.Unsupported)):
                    attempt.deadline = now
                else:
                    delay = attempt.next_delay(now)
                    if isinstance(error, (base.HostRefused, PermissionError)):
                        attempt.deadline = now
                    await self._sleep(delay)

    @asynccontextmanager
    async def _image(self, machine_id: t.MachineId) -> AsyncIterator[None]:
        """The machine's image lock, kept only while someone holds or waits for it."""
        lock = self._images.setdefault(machine_id, asyncio.Lock())
        self._image_users[machine_id] += 1
        try:
            async with lock:
                yield
        finally:
            self._image_users[machine_id] -= 1
            if not self._image_users[machine_id]:
                del self._image_users[machine_id], self._images[machine_id]

    async def drop_stray_image(self, machine_id: t.MachineId) -> bool:
        """Decides on the rows of this moment. An operation that begins after that
        observes after the lock, so it never takes the doomed image for its own."""
        async with self._image(machine_id):
            with self._store.transaction() as tx:
                row, active = tx.machine(machine_id), tx.active_operation(machine_id)
            if active or (row and row.state in KEEPS_ITS_IMAGE):
                return False
            await self._runtime.remove_image(machine_id)
            return True

    def _drained(self, machine: t.Machine) -> bool:
        """A queued resume waits it out: giving up would drop its memory image."""
        waiting = machine.state is S.STARTING and not machine.instance_id
        return self.draining and waiting

    def _never_fits(self, machine: t.Machine) -> bool:
        """A smaller config can leave a waiter too big. It must not hold the queue."""
        if machine.instance_id or machine.state not in (S.STARTING, S.RESUMING):
            return False
        mem_mib = machine.mem_mib + self._runtime.capabilities().overhead_mib
        return not fits_an_empty_pool(machine.vcpus, mem_mib, self._budget)

    async def _observe(self, machine: t.Machine, now: datetime) -> Observed:
        instances = await self._runtime.list_instances()
        deleting = machine.state is S.DELETING
        listed = await self._runtime.list_disks()
        disks = {d.machine_id for d in listed if d.complete or deleting}
        images = {i.machine_id for i in await self._runtime.list_images()}
        mine = [i for i in instances if i.machine_id == machine.id]
        current = [i for i in mine if i.instance_id == machine.instance_id]
        ready = any(i.phase == "ready" for i in current)
        return Observed(
            now, machine.id in disks, machine.id in images,
            mine[0].instance_id if mine else None,
            ready and not self._restored_orphans(machine), gave_up=False,
        )  # fmt: skip

    def _restored_orphans(self, machine: t.Machine) -> list[t.Exec]:
        """A resume is not ready while the guest may hold a command nobody owns."""
        if machine.state is not S.RESUMING:
            return []
        with self._store.transaction() as tx:
            return [r for r in tx.open_execs() if r.machine_id == machine.id]

    async def _perform(self, read: t.Machine, seen: Observed, step: Step) -> None:
        if step.kind is K.COMMIT_DELETED:
            self.disk_removed(step.machine.id)
        if step.kind not in PHASES and step.kind is not Egress.SEND:
            return self._commit(read, step)
        self._begin(step, seen.at)
        m, runtime = step.machine, self._runtime
        match step.kind:
            case K.ACQUIRE_SLOT:
                self.admit()
                if not self._holds_slot(m.id):
                    raise _Parked
            case K.MAKE_DISK:
                self._refuse_unsaved(m)
                await runtime.ensure_disk(m.id, m.disk_gib, m.snapshot_id)
            case K.LAUNCH:
                if why := self.unwalled():
                    raise base.RuntimeUnavailable(why)
                status = await runtime.ensure_instance(self._spec(m))
                if status.phase == "exited" and m.state is not S.RESUMING:
                    await runtime.destroy_instance(status.instance_id)
                if status.phase != "ready":
                    raise base.RuntimeUnavailable(
                        f"guest {status.phase}: {status.exit_reason or 'not ready'}"
                    )
                for row in self._restored_orphans(m):
                    await kill_orphan(self._store, runtime, row)
            case K.SNAP_IMAGE:
                await runtime.suspend_instance(seen.instance)
            case K.DESTROY:
                grace = step.operation.grace_seconds or 0
                await runtime.destroy_instance(seen.instance, grace)
            case K.DROP_IMAGE:
                await runtime.remove_image(m.id)
            case K.REMOVE_DISK:
                await runtime.remove_disk(m.id)
            case Saving.SAVE:
                size = await self._save(m.id, snapshot_of(step.operation))
                self._commit(read, self._succeeded(step), size)
            case Egress.SEND:
                await runtime.update_egress(m.instance_id, network(m))
                self._commit(read, self._succeeded(step))

    def _succeeded(self, step: Step) -> Step:
        ended = replace(
            step.operation, state=OpState.SUCCEEDED, updated_at=self._now(),
            phase=PHASES.get(step.kind),
        )  # fmt: skip
        return step._replace(operation=ended)

    async def _save(self, machine_id: t.MachineId, id: t.SnapshotId) -> int:
        """A delete ends the operation, not the copy, and only the row can sweep what
        the copy leaves. _begin refuses an ended operation, so none joins this set."""
        self.saving.add(id)
        try:
            return await self._runtime.save_snapshot(machine_id, id)
        finally:
            self.saving.discard(id)

    def _refuse_unsaved(self, machine: t.Machine) -> None:
        """A fork's create waits for its snapshot, and the parent's commit kicks it.
        No await comes between this read and the park, so that kick is not lost."""
        if machine.snapshot_id is None:
            return
        with self._store.transaction() as tx:
            source = tx.snapshot_by_ref(machine.snapshot_id)
        if source and source.state is t.SnapshotState.SAVING:
            raise _Parked
        if source is None or source.state is not t.SnapshotState.READY:
            raise base.DiskMissing(machine.id)

    def _begin(self, step: Step, at: datetime) -> None:
        to = OpState.QUEUED if step.kind is K.ACQUIRE_SLOT else OpState.RUNNING
        phase = PHASES.get(step.kind)
        op = replace(step.operation, state=to, phase=phase, updated_at=at)
        with self._store.transaction() as tx:
            if not tx.write_operation(op):
                raise _Stale
            if phase is Phase.WAITING_FOR_SLOT and step.operation.phase is not phase:
                tx.append_event(at, "slot_wanted", {}, op.machine_id, op.id)

    def admit(self) -> None:
        """A kick after a grant is safe: a task parks only after reading its slot."""
        if self.draining:
            return
        at, overhead = self._now(), self._runtime.capabilities().overhead_mib
        with self._store.transaction() as tx:
            slots = tx.slots()
            room = self._budget.max_instances - len(slots)
            queue = tx.wanting(overhead, max(room, 0) + 1, joined=True)
            sizes = {entry.operation.id: entry for entry in queue}
            chosen = admit(queue, slots, self._budget)
            for operation in chosen:
                id = operation.machine_id
                slot = t.Slot(
                    machine_id=id, instance_id=t.InstanceId(f"i_{uuid4().hex[:26]}"),
                    vcpus=sizes[operation.id].vcpus,
                    mem_mib=sizes[operation.id].mem_mib, acquired_at=at,
                )  # fmt: skip
                tx.acquire_slot(slot, self._budget)
                tx.write_machine(granted(tx.machine(id), at))
                wait = {"waitMs": (at - operation.enqueued_at) // MILLISECOND}
                tx.append_event(at, "slot_granted", wait, id, operation.id)
        for operation in chosen:
            waited = (at - operation.enqueued_at).total_seconds()
            self.metrics.queue_wait.labels(operation.priority).observe(waited)
            self.kick(operation.machine_id)

    def refuses(self, tx, machine: t.Machine, operation: t.Operation) -> str | None:
        """Why a start the reconciler asks for would not get a slot now, as a start
        with failFast would not."""
        if self.draining:
            return "hostboxd is draining"
        if why := self.unwalled():
            return why
        budget, overhead = self._budget, self._runtime.capabilities().overhead_mib
        mine = Waiting(
            operation=operation, vcpus=machine.vcpus,
            mem_mib=machine.mem_mib + overhead,
        )  # fmt: skip
        slots = tx.slots()
        room = max(budget.max_instances - len(slots), 0)
        ahead = tx.wanting(overhead, room + 1, joined=False)
        if operation in admit([*ahead, mine], slots, budget):
            return None
        mem = sum(slot.mem_mib for slot in slots)
        queued = f", with {len(ahead)} waiting ahead of it" * bool(ahead)
        return (
            f"no slot is free: {len(slots)} of {budget.max_instances} slots and "
            f"{mem} of {budget.mem_budget_mib} MiB are held{queued}; start it when a "
            "slot is free"
        )

    def _holds_slot(self, machine_id: t.MachineId) -> bool:
        with self._store.transaction() as tx:
            return tx.machine(machine_id).instance_id is not None

    def _commit(self, read: t.Machine, step: Step, saved: int | None = None) -> None:
        machine = step.machine
        with self._store.transaction() as tx:
            written = tx.write_machine(replace(machine, revision=read.revision))
            if not (written and tx.write_operation(step.operation)):
                raise _Stale
            if machine.instance_id is None:
                tx.release_slot(machine.id, machine.updated_at)
            if step.operation.type is t.OperationType.SNAPSHOT:
                tx.settle_snapshot(machine.id, saved)
            waiting = tx.waiting_on(machine.id)
            retired = _retire_a_fork(tx, machine, step.operation)
        for id in waiting:
            self.kick(id)
        if retired:
            self.snapshot_retired()
        if step.operation.state in ENDED:
            self.metrics.ended(machine, step.operation)
        if machine.state in t.RESTING_STATES:
            self.admit()

    def _spec(self, machine: t.Machine) -> base.InstanceSpec:
        return base.InstanceSpec(
            machine.instance_id, machine.id, self._store.meta.install_id,
            machine.run_started_at.isoformat(), machine.template_digest,
            machine.vcpus, machine.mem_mib, network(machine), dict(machine.env),
            restore=machine.state is S.RESUMING,
        )  # fmt: skip
