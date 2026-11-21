import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import uuid4

from hostbox.domain import types as t
from hostbox.domain.idle import STOP_GRACE_SECONDS, Signals, decide
from hostbox.domain.lifecycle import request
from hostbox.engine.converger import Converger
from hostbox.runtime import base
from hostbox.store.store import Store

TICK_SECONDS = 15
PURGE_EVERY = timedelta(hours=1)
TRIM_BATCHES = 10


class Plan(NamedTuple):
    machine: t.Machine
    kind: t.OperationType
    trigger: t.OperationTrigger


class Reaper:
    def __init__(
        self, store: Store, runtime: base.Runtime, converger: Converger, *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        unsure: Callable[[t.Machine], bool] = lambda _: False,
    ) -> None:  # fmt: skip
        self._store = store
        self._runtime = runtime
        self._converger = converger
        self._now = now
        self._sleep = sleep
        self._unsure = unsure
        self._operations_after = 0

    def look(self) -> list[Plan]:
        now, draining = self._now(), self._converger.draining
        with self._store.transaction() as tx:
            rows, ends = tx.live_machines(), tx.lease_ends()
            busy = {o.machine_id: o.type for o in tx.active_operations()}
        plans = []
        for row in filter(lambda row: not self._unsure(row), rows):
            signals = Signals(
                active=busy.get(row.id), lease_ends=ends.get(row.id), draining=draining
            )
            if decision := decide(row, now, signals):
                plans.append(Plan(row, *decision))
        return plans

    def act(self, plans: list[Plan]) -> dict[str, object]:
        actions, stale, metrics = [], 0, self._converger.metrics
        for machine, kind, trigger in plans:
            grace = STOP_GRACE_SECONDS if kind is t.OperationType.STOP else None
            outcome = request(
                machine, kind, self._runtime.capabilities(), now=self._now(),
                operation_id=t.OperationId(f"op_{uuid4().hex[:26]}"),
                trigger=trigger, grace_seconds=grace,
            )  # fmt: skip
            if not isinstance(outcome, tuple):
                continue
            row, operation = outcome
            with self._store.transaction() as tx:
                written = tx.submit(machine, row, operation)
            if not written:
                stale += 1
                metrics.reaper_stale_writes.inc()
                continue
            self._converger.kick(machine.id)
            metrics.reaper_actions.labels(trigger).inc()
            actions.append({
                "machineId": machine.id, "operationId": operation.id,
                "type": kind, "trigger": trigger,
            })  # fmt: skip
        return {"actions": actions, "staleWrites": stale}

    def reap(self) -> dict[str, object]:
        return self.act(self.look())

    def purge(self) -> None:
        now = self._now()
        with self._store.transaction() as tx:
            tx.purge_idempotency(now)
            tx.purge_tombstones(now)

    async def trim(self) -> int:
        """Retention of `events` and `operations`, a batch a commit, so no commit
        holds the loop long."""
        gone = 0
        for _ in range(TRIM_BATCHES):
            with self._store.transaction() as tx:
                went = tx.trim_events(self._now())
            gone += went
            if not went:
                break
            await asyncio.sleep(0)
        for _ in range(TRIM_BATCHES):
            with self._store.transaction() as tx:
                went, self._operations_after = tx.trim_operations(
                    self._now(), self._operations_after
                )
            gone += went
            if not self._operations_after:
                break
            await asyncio.sleep(0)
        return gone

    async def run(self) -> None:
        purge_at = None
        while True:
            try:
                now = self._now()
                if purge_at is None or now >= purge_at:
                    self.purge()
                    purge_at = now + PURGE_EVERY
                await self.trim()
                self.reap()
            except Exception:
                logging.exception("a reaper tick failed")
            await self._sleep(TICK_SECONDS)
