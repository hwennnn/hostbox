import asyncio
import functools
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from functools import partial

from hostbox.domain import invariants
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.errors import OperationErrorCode
from hostbox.domain.lifecycle import request
from hostbox.domain.types import TRANSITIONAL_STATES, Budget, DesiredState, Machine
from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationType as T
from hostbox.engine.converger import Converger
from hostbox.engine.reconciler import Reconciler
from hostbox.runtime.fake import FakeHost, FakeRuntime
from hostbox.store.store import Store

ROOMY = Budget(max_instances=8, mem_budget_mib=8192, vcpu_budget=8)
EPOCH = datetime(2026, 11, 6, tzinfo=UTC)
ROW = dict.fromkeys(f.name for f in fields(Machine)) | dict(
    state=S.CREATING, revision=0, template_id="base", template_version="1",
    template_digest="sha256:b", vcpus=1, mem_mib=512, disk_gib=1, priority="batch",
    idle_action="stop", idle_after_seconds=60, max_run_minutes=-1, egress_mode="none",
    egress_hosts=(), secrets=(), metadata={}, env={}, last_activity_at=EPOCH,
    created_at=EPOCH, updated_at=EPOCH, start_on_boot=False,
)  # fmt: skip


def bounded(test):
    @functools.wraps(test)
    def run_test(*args, **kwargs):
        return asyncio.run(asyncio.wait_for(test(*args, **kwargs), 20))

    return run_test


class Clock:
    def __init__(self):
        self.at, self.naps = EPOCH, []

    def now(self):
        self.at += timedelta(milliseconds=1)
        return self.at

    async def sleep(self, seconds):
        self.naps.append(seconds)
        self.at += timedelta(seconds=seconds)
        await asyncio.sleep(0)


def store_without_fsync(path):
    store = Store(path)
    store._conn.execute("PRAGMA synchronous = OFF")
    store._fsync_wal = lambda: None
    return store


class Rig:
    def __init__(self, path, suspend=True, budget=ROOMY, runtime_of=None):
        self.path, self.budget, self.operations = path, budget, []
        self.clock, self.host = Clock(), FakeHost()
        self.store = store_without_fsync(path)
        caps = Capabilities(suspend, False, False, False, 0)
        fake = partial(FakeRuntime, caps, host=self.host)
        self.runtime = (runtime_of or fake)(self.store.meta.install_id)
        self.build()

    def build(self):
        timing = dict(now=self.clock.now, sleep=self.clock.sleep)
        self.converger = Converger(self.store, self.runtime, self.budget, **timing)
        self.reconciler = Reconciler(
            self.store, self.runtime, self.converger, now=self.clock.now
        )

    def restart(self):
        self.converger.cancel()
        self.store.close()
        self.store = store_without_fsync(self.path)
        self.build()
        self.converger.recover()

    def reboot(self):
        self.runtime.lose_every_instance()
        self.restart()

    async def tick(self):
        report = await self.reconciler.tick()
        await self.converger.settle()
        return report

    def machine(self, id="m_1"):
        with self.store.transaction() as tx:
            return tx.machine(id)

    def operation(self, id=None):
        with self.store.transaction() as tx:
            return tx.operation(id or self.operations[-1])

    def slots(self):
        with self.store.transaction() as tx:
            return tx.slots()

    def ask(self, kind, id="m_1", want=DesiredState.RUNNING, **options):
        operation_id = f"op_{len(self.operations)}"
        read = self.machine(id)
        if kind is T.CREATE:
            read = Machine(**ROW | dict(id=id, name=id, desired_state=want))
        caps = self.runtime.capabilities()
        row, operation = request(
            read, kind, caps, operation_id=operation_id, now=EPOCH, **options
        )
        with self.store.transaction() as tx:
            if kind is T.CREATE:
                tx.insert_machine(row)
            else:
                assert tx.write_machine(replace(row, revision=read.revision))
            if active := tx.active_operation(id):
                code = OperationErrorCode.SUPERSEDED
                ended = replace(active, state=OpState.FAILED, error_code=code)
                assert tx.write_operation(ended)
            tx.insert_operation(operation)
        self.operations.append(operation_id)
        self.converger.kick(id)

    async def play(self, kind, id="m_1", **options):
        self.ask(kind, id, **options)
        await self.converger.settle()

    async def until(self, ready):
        while not ready():
            await asyncio.sleep(0)

    async def check_rules(self):
        with self.store.transaction() as tx:
            rows, slots = tx.machines(), tx.slots()
            active = {o.machine_id for o in tx.active_operations()}
            for row in rows:
                stale = replace(row, revision=row.revision - 1, state=S.STOPPING)
                assert tx.write_machine(stale) is None, "I11"
        instances = await self.runtime.list_instances()
        disks = {d.machine_id for d in await self.runtime.list_disks()}
        images = {i.machine_id: i.run for i in await self.runtime.list_images()}
        guests = [i.machine_id for i in instances]
        held = {s.machine_id: s.instance_id for s in slots}
        assert not invariants.in_rows(rows, slots, active, self.budget)
        pairs = [(i.machine_id, i.instance_id) for i in instances]
        named = set(held.items())
        assert not invariants.on_host(rows, pairs, named, disks, images)
        ready = {i.machine_id for i in instances if i.phase == "ready"}
        assert not ready & images.keys(), "I13"
        assert len(guests) == len(set(guests)), "I1"
        assert len(slots) <= self.budget.max_instances, "I2"
        assert sum(s.mem_mib for s in slots) <= self.budget.mem_budget_mib, "I2"
        assert sum(s.vcpus for s in slots) <= self.budget.vcpu_budget, "I2"
        assert all(held.get(i.machine_id) == i.instance_id for i in instances), "I3"
        assert len(set(held.values())) == len(held), "I4"
        rest = {S.STOPPED, S.SUSPENDED, S.ERROR, S.DELETED, S.CREATING}
        for row in rows:
            state, id = row.state, row.id
            assert state not in rest or id not in held, "I5"
            assert (state in TRANSITIONAL_STATES) == (id in active), "I6"
            if state is S.SUSPENDED:
                assert id in disks, "I7"
                assert images.get(id) == row.run_started_at.isoformat(), "I7"
            if state in (S.STOPPED, S.STARTING):
                assert id in disks and id not in images, "I8"
            if state in (S.RUNNING, S.STOPPING, S.SUSPENDING):
                assert id in disks, "I9"
            if state is S.DELETED:
                assert id not in disks | set(images) | set(held) | set(guests), "I10"
            assert state is not S.RUNNING or id not in images, "I13"
            moved = state in (S.SUSPENDING, S.SUSPENDED, S.RESUMING) or id in images
            assert self.runtime.capabilities().suspend or not moved, "I12"
