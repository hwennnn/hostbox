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
