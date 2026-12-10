from contextlib import closing
from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from hostbox.domain.admission import RANK, Waiting, admit, short
from hostbox.domain.types import (
    Budget,
    InstanceId,
    MachineId,
    Operation,
    OperationId,
    OperationPhase,
    OperationState,
    OperationTrigger,
    OperationType,
    Priority,
    Slot,
)
from hostbox.store.store import Store

EPOCH = datetime(2026, 11, 5, tzinfo=UTC)
POOL = Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4)
BATCH, INTERACTIVE = Priority.BATCH, Priority.INTERACTIVE


def entry(index, priority=BATCH, age=None, vcpus=1, mem_mib=512):
    at = EPOCH + timedelta(seconds=index if age is None else age)
    operation = Operation(
        id=OperationId(f"op{index}"), machine_id=MachineId(f"m{index}"),
        type=OperationType.START, state=OperationState.QUEUED,
        phase=OperationPhase.WAITING_FOR_SLOT, trigger=OperationTrigger.API,
        priority=priority, enqueued_at=at, grace_seconds=None, error_code=None,
        error_message=None, created_at=at, updated_at=at,
    )  # fmt: skip
    return Waiting(operation=operation, vcpus=vcpus, mem_mib=mem_mib)


def slot(index, vcpus=1, mem_mib=512):
    return Slot(
        machine_id=MachineId(f"held{index}"), instance_id=InstanceId(f"i{index}"),
        vcpus=vcpus, mem_mib=mem_mib, acquired_at=EPOCH,
    )  # fmt: skip


def within(reserved, budget):
    return (
        len(reserved) <= budget.max_instances
        and sum(r.mem_mib for r in reserved) <= budget.mem_budget_mib
        and sum(r.vcpus for r in reserved) <= budget.vcpu_budget
    )


def ids(operations):
    return [o.id for o in operations]


vcpus = st.integers(1, 4)
mems = st.integers(1, 8).map(lambda n: n * 128)
queues = st.lists(
    st.tuples(st.sampled_from(Priority), st.integers(0, 5), vcpus, mems), max_size=12
).map(lambda rows: [entry(i, *row) for i, row in enumerate(rows)])
held = st.lists(st.tuples(vcpus, mems), max_size=6).map(
    lambda rows: [slot(i, *row) for i, row in enumerate(rows)]
)


@st.composite
def pools(draw):
    waiting, slots = draw(queues), draw(held)
    budget = Budget(
        max_instances=max(0, len(slots) + draw(st.integers(-1, 6))),
        mem_budget_mib=max(
            0, sum(s.mem_mib for s in slots) + draw(st.integers(-1, 24)) * 128
        ),
        vcpu_budget=max(0, sum(s.vcpus for s in slots) + draw(st.integers(-1, 12))),
    )
    return waiting, slots, budget


@settings(max_examples=500)
@given(pools())
def test_never_exceeds_budget(pool):
    waiting, slots, budget = pool
    granted = set(ids(admit(*pool)))
    chosen = [w for w in waiting if w.operation.id in granted]
    assert not granted or within([*slots, *chosen], budget)


@settings(max_examples=500)
@given(pools())
def test_oldest_of_a_priority_is_never_passed(pool):
    granted = set(ids(admit(*pool)))
    operations = [w.operation for w in pool[0]]
    for younger in (o for o in operations if o.id in granted):
        passed = [
            o for o in operations
            if o.id not in granted
            and o.priority is younger.priority
            and o.enqueued_at < younger.enqueued_at
        ]  # fmt: skip
        assert not passed


@settings(max_examples=500)
@given(pools())
def test_the_queue_stops_only_at_one_that_does_not_fit(pool):
    def rank(w):
        return w.operation.priority is BATCH, w.operation.enqueued_at

    waiting, slots, budget = pool
    queue = sorted(waiting, key=rank)
    granted = admit(*pool)
    assert granted == [w.operation for w in queue[: len(granted)]]
    if rest := queue[len(granted) :]:
        assert not within([*slots, *queue[: len(granted)], rest[0]], budget)


def test_a_thousand_waiting_on_four_slots_grants_the_four_oldest():
    waiting = [entry(i) for i in reversed(range(1000))]
    assert ids(admit(waiting, [], POOL)) == ["op0", "op1", "op2", "op3"]


def test_a_full_pool_grants_nothing():
    assert admit([entry(0)], [slot(i) for i in range(4)], POOL) == []


def test_short_names_each_limit_that_binds_with_the_need_and_what_is_free():
    slots = [slot(0, vcpus=2, mem_mib=1536), slot(1, vcpus=1, mem_mib=512)]
    big = entry(9, vcpus=2, mem_mib=1024)
    assert short(big, [], slots, POOL, 0) == (
        "it reserves 1024 MiB of memory, and 0 of 2048 MiB are free; it asks for "
        "vcpus 2, and 1 of 4 vCPUs are free"
    )
    full = [slot(i, vcpus=0) for i in range(4)]
    assert short(entry(9), [], full, POOL, 0) == (
        "4 of 4 slots are held; it reserves 512 MiB of memory, and 0 of 2048 MiB are "
        "free"
    )
    over = [slot(0, mem_mib=2560)]
    assert "and 0 of 2048 MiB are free; machines" in short(
        entry(9), [entry(1)], over, POOL, 0
    )
    assert short(entry(9), [], [], POOL, 0) is None


def test_interactive_goes_before_an_older_batch():
    waiting = [entry(0, BATCH), entry(1, INTERACTIVE)]
    slots = [slot(i) for i in range(3)]
    assert ids(admit(waiting, slots, POOL)) == ["op1"]


def test_interactive_passes_a_batch_that_does_not_fit():
    waiting = [entry(0, BATCH, mem_mib=2048), entry(1, INTERACTIVE)]
    assert ids(admit(waiting, [slot(0)], POOL)) == ["op1"]


def test_a_large_machine_holds_back_younger_small_ones():
    waiting = [entry(0, mem_mib=2048), entry(1), entry(2)]
    assert admit(waiting, [slot(0)], POOL) == []


def test_batch_does_not_pass_an_interactive_that_does_not_fit():
    waiting = [entry(0, INTERACTIVE, mem_mib=2048), entry(1, BATCH)]
    assert admit(waiting, [slot(0)], POOL) == []


def test_each_limit_holds_on_its_own():
    two_cpus = entry(0, vcpus=2, mem_mib=128)
    assert admit([two_cpus], [slot(0, vcpus=3, mem_mib=128)], POOL) == []
    big = entry(0, vcpus=1, mem_mib=1024)
    assert admit([big], [slot(0, vcpus=1, mem_mib=1536)], POOL) == []
    roomy = Budget(max_instances=2, mem_budget_mib=8192, vcpu_budget=40)
    assert admit([entry(0)], [slot(0), slot(1)], roomy) == []


def test_a_grant_may_fill_the_budget_exactly():
    last = entry(0, vcpus=2, mem_mib=1024)
    slots = [slot(0, vcpus=2, mem_mib=1024)]
    assert ids(admit([last], slots, POOL)) == ["op0"]


def rank(entry):
    return RANK[entry.operation.priority], entry.operation.enqueued_at


def reserved(entry):
    operation = entry.operation
    return Slot(
        machine_id=operation.machine_id, instance_id=InstanceId(f"i_{operation.id}"),
        vcpus=entry.vcpus, mem_mib=entry.mem_mib, acquired_at=EPOCH,
    )  # fmt: skip


@settings(max_examples=100, deadline=None)
@given(pools())
def test_admit_and_acquire_slot_agree(tmp_path_factory, pool):
    waiting, slots, budget = pool
    queue = sorted(waiting, key=rank)
    granted = admit(*pool)
    roomy = Budget(max_instances=99, mem_budget_mib=2**20, vcpu_budget=999)
    with closing(Store(tmp_path_factory.mktemp("agree") / "db")) as store:
        with store.transaction() as tx:
            assert all(tx.acquire_slot(held, roomy) for held in slots)
            for entry in queue[: len(granted)]:
                assert tx.acquire_slot(reserved(entry), budget)
            for entry in queue[len(granted) :][:1]:
                assert tx.acquire_slot(reserved(entry), budget) is None
