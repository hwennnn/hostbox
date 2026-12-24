"""Collect pool, operation and runtime metrics for Prometheus."""

from collections import Counter as Tally
from collections.abc import Collection, Iterable, Mapping
from functools import partial

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    disable_created_metrics,
    generate_latest,
)
from prometheus_client.core import CounterMetricFamily

from hostbox.domain import types as t

disable_created_metrics()
BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 300, 1800)
STEP_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
RULES = tuple(f"I{n}" for n in range(1, 11))


class Metrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        gauge, counter = partial(self._add, Gauge), partial(self._add, Counter)
        timer = partial(self._add, Histogram, buckets=BUCKETS)
        self.machines = gauge("hostbox_machines", "state")
        self.slots_held = gauge("hostbox_slots_held")
        self.slot_mem_reserved = gauge("hostbox_slot_mem_reserved_mib")
        self.slot_mem_budget = gauge("hostbox_slot_mem_budget_mib")
        self.queue_depth = gauge("hostbox_queue_depth", "priority")
        self.queue_wait = timer("hostbox_queue_wait_seconds", "priority")
        self.operation = timer("hostbox_operation_seconds", "type", "outcome")
        self.create_to_ready = timer("hostbox_create_to_ready_seconds", "template")
        self.exec_overhead = timer("hostbox_exec_overhead_seconds")
        steps = "hostbox_runtime_step_seconds"
        self.runtime_step = timer(steps, "step", buckets=STEP_BUCKETS)
        self.execs = counter("hostbox_execs_total", "outcome")
        self.reaper_actions = counter("hostbox_reaper_actions_total", "trigger")
        self.reaper_stale_writes = counter("hostbox_reaper_stale_writes_total")
        self.orphan_instances = counter("hostbox_orphan_instances_total")
        self.orphan_disks = gauge("hostbox_orphan_disks")
        self.invariant_violations = gauge("hostbox_invariant_violations", "rule")
        self.reconcile = timer("hostbox_reconcile_seconds")
        self.instance_mem = gauge("hostbox_instance_mem_bytes", "machine")
        self.instance_cpu = gauge("hostbox_instance_cpu_seconds", "machine")
        self.disk_used = gauge("hostbox_disk_used_bytes", "machine")
        self.egress = EgressCounts()
        self.audit_lost = Lost()
        self.registry.register(self.egress)
        self.registry.register(self.audit_lost)

    def _add(self, kind, name: str, *labels: str, **more: object):
        said = name.removeprefix("hostbox_").replace("_", " ")
        return kind(name, said, labels, registry=self.registry, **more)

    def ended(self, machine: t.Machine, operation: t.Operation) -> None:
        took = (operation.updated_at - operation.created_at).total_seconds()
        self.operation.labels(operation.type, operation.state).observe(took)
        made = operation.type is t.OperationType.CREATE
        if made and machine.state is t.MachineState.RUNNING:
            self.create_to_ready.labels(machine.template_id).observe(took)

    def stepped(self, steps: Iterable[tuple[str, float]]) -> None:
        for name, seconds in steps:
            self.runtime_step.labels(name).observe(seconds)

    def publish(
        self, machines: Iterable[t.Machine], slots: Collection[t.Slot],
        queue: Iterable[t.Operation], budget: t.Budget,
        orphan_disks: int, violations: Mapping[str, int],
        egress: Mapping[tuple[str, str], int],
    ) -> bytes:  # fmt: skip
        states = Tally(machine.state for machine in machines)
        wants = Tally(operation.priority for operation in queue)
        for state in t.MachineState:
            if state is not t.MachineState.DELETED:
                self.machines.labels(state).set(states[state])
        for priority in t.Priority:
            self.queue_depth.labels(priority).set(wants[priority])
        for rule in RULES:
            self.invariant_violations.labels(rule).set(violations.get(rule, 0))
        self.slots_held.set(len(slots))
        self.slot_mem_reserved.set(sum(slot.mem_mib for slot in slots))
        self.slot_mem_budget.set(budget.mem_budget_mib)
        self.orphan_disks.set(orphan_disks)
        self.egress.seen = dict(egress)
        return generate_latest(self.registry)


class EgressCounts:
    """The proxy's counts as last read: a machine the proxy forgot has none."""

    def __init__(self) -> None:
        self.seen: dict[tuple[str, str], int] = {}

    def collect(self):
        labels = ("machine", "result")
        family = CounterMetricFamily(
            "hostbox_egress_requests", "egress requests", labels=labels
        )
        for key, count in sorted(self.seen.items()):
            family.add_metric(key, count)
        yield family


class Lost:
    """Entries of the audit trail dropped unwritten, as the store last counted."""

    def __init__(self) -> None:
        self.seen = 0

    def collect(self):
        said = "audit entries lost"
        yield CounterMetricFamily("hostbox_audit_lost", said, value=self.seen)
