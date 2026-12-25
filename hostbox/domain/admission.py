"""Allocate pool capacity in priority order, oldest request first."""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime

from hostbox.domain.types import Budget, Operation, Priority, Slot

RANK = {Priority.INTERACTIVE: 0, Priority.BATCH: 1}


@dataclass(frozen=True, slots=True, kw_only=True)
class Waiting:
    operation: Operation
    vcpus: int
    mem_mib: int


def _queue_order(entry: Waiting) -> tuple[int, datetime]:
    return RANK[entry.operation.priority], entry.operation.enqueued_at


def fits_an_empty_pool(vcpus: int, mem_mib: int, budget: Budget) -> bool:
    return vcpus <= budget.vcpu_budget and mem_mib <= budget.mem_budget_mib


def admit(
    waiting: Iterable[Waiting], slots: Sequence[Slot], budget: Budget
) -> list[Operation]:
    held = len(slots)
    mem_mib = sum(slot.mem_mib for slot in slots)
    vcpus = sum(slot.vcpus for slot in slots)
    granted = []
    for entry in sorted(waiting, key=_queue_order):
        held, mem_mib, vcpus = held + 1, mem_mib + entry.mem_mib, vcpus + entry.vcpus
        if (
            held > budget.max_instances
            or mem_mib > budget.mem_budget_mib
            or vcpus > budget.vcpu_budget
        ):
            break
        granted.append(entry.operation)
    return granted


def short(
    mine: Waiting, waiting: Sequence[Waiting], slots: Sequence[Slot], budget: Budget,
    overhead_mib: int,
) -> str | None:  # fmt: skip
    """Why admit would not grant `mine` now, in the numbers of GET /v1/pool, or None
    if it would."""
    if mine.operation in admit([*waiting, mine], slots, budget):
        return None
    mem_mib = sum(slot.mem_mib for slot in slots)
    vcpus = sum(slot.vcpus for slot in slots)
    said = []
    if len(slots) >= budget.max_instances:
        said.append(f"{len(slots)} of {budget.max_instances} slots are held")
    if mem_mib + mine.mem_mib > budget.mem_budget_mib:
        asked = mine.mem_mib - overhead_mib
        parts = f" (memMiB {asked} and {overhead_mib} for the runtime)"
        parts *= bool(overhead_mib)
        free = max(budget.mem_budget_mib - mem_mib, 0)
        said.append(
            f"it reserves {mine.mem_mib} MiB of memory{parts}, and {free} of "
            f"{budget.mem_budget_mib} MiB are free"
        )
    if vcpus + mine.vcpus > budget.vcpu_budget:
        free = max(budget.vcpu_budget - vcpus, 0)
        said.append(
            f"it asks for vcpus {mine.vcpus}, and {free} of {budget.vcpu_budget} vCPUs "
            "are free"
        )
    if not said:
        return (
            "machines waiting in the queue go first, though the pool has room for it "
            "alone"
        )
    ahead = any(_queue_order(entry) < _queue_order(mine) for entry in waiting)
    return "; ".join(said) + "; machines waiting in the queue go first too" * ahead
