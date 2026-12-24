"""Check consistency within the store and against the running host."""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping

from hostbox.domain import types as t
from hostbox.domain.types import MachineState as S

HOLDS_NO_SLOT = (S.STOPPED, S.SUSPENDED, S.ERROR, S.DELETED, S.CREATING)
COLD = (S.STOPPED, S.STARTING)
WARM = (S.RUNNING, S.STOPPING, S.SUSPENDING)


def in_rows(
    machines: Iterable[t.Machine], slots: Collection[t.Slot],
    active: Collection[t.MachineId], budget: t.Budget,
) -> Counter[str]:  # fmt: skip
    """I2, I4, I5, and I6: what the database can answer alone, on one read."""
    held = {slot.machine_id for slot in slots}
    over = (
        len(slots) > budget.max_instances
        or sum(slot.mem_mib for slot in slots) > budget.mem_budget_mib
        or sum(slot.vcpus for slot in slots) > budget.vcpu_budget
    )
    shared = len(slots) - len({slot.instance_id for slot in slots})
    found = Counter(I2=int(over), I4=shared)
    for machine in machines:
        found["I5"] += machine.state in HOLDS_NO_SLOT and machine.id in held
        moving = machine.state in t.TRANSITIONAL_STATES
        found["I6"] += moving != (machine.id in active)
    return +found


def on_host(
    machines: Iterable[t.Machine], guests: Collection[tuple[str, str]],
    named: Collection[tuple[str, str]], disks: Collection[str],
    images: Mapping[str, str],
) -> Counter[str]:  # fmt: skip
    """I1, I3, and I7 to I10. A guest and a name are (machine id, instance id). A row
    counts only if the listing speaks for it, so the caller leaves out a moving one."""
    owners = [owner for owner, _ in guests]
    found = Counter(
        I1=len(owners) - len(set(owners)),
        I3=sum(guest not in named for guest in guests),
    )
    for machine in machines:
        id, state = machine.id, machine.state
        if state is S.SUSPENDED:
            run = machine.run_started_at and machine.run_started_at.isoformat()
            found["I7"] += id not in disks or images.get(id) != run
        found["I8"] += state in COLD and (id not in disks or id in images)
        found["I9"] += state in WARM and id not in disks
        left = id in disks or id in images or id in owners
        found["I10"] += state is S.DELETED and left
    return +found
