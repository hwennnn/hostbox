"""Schedule idle and expiry actions and trim old records."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import NamedTuple
from uuid import uuid4

from hostbox.domain import types as t
from hostbox.domain.idle import STOP_GRACE_SECONDS, Signals, decide
from hostbox.domain.lifecycle import request
from hostbox.engine.converger import Converger
from hostbox.runtime import base
from hostbox.store.store import Store, Transaction

TICK_SECONDS = 15
PURGE_EVERY = timedelta(hours=1)
TRIM_BATCHES = 10


class Plan(NamedTuple):
    machine: t.Machine
    kind: t.OperationType
    trigger: t.OperationTrigger


class Reaper:
    """Plan from a consistent read, then submit only plans still current."""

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
        with self._store.read() as tx:
            rows, ends = tx.live_machines(), tx.lease_ends()
            busy = {o.machine_id: o.type for o in tx.active_operations()}
        plans = []
        for row in rows:
            if self._unsure(row):
                continue  # Reconciliation may still correct the recorded run.
            signals = Signals(
                active=busy.get(row.id), lease_ends=ends.get(row.id), draining=draining
            )
            if decision := decide(row, now, signals):
                plans.append(Plan(row, *decision))
        return plans

    def asked(self, plan: Plan) -> tuple[t.Machine, t.Operation] | None:
        machine, kind, trigger = plan
        grace = STOP_GRACE_SECONDS if kind is t.OperationType.STOP else None
        outcome = request(
            machine, kind, self._runtime.capabilities(), now=self._now(),
            operation_id=t.OperationId(f"op_{uuid4().hex[:26]}"),
            trigger=trigger, grace_seconds=grace,
        )  # fmt: skip
        return outcome if isinstance(outcome, tuple) else None

    def acted(self, plan: Plan, written: bool) -> None:
        """Wake the driver only after a successful compare-and-swap."""
        metrics = self._converger.metrics
        if not written:
            metrics.reaper_stale_writes.inc()
            return
        self._converger.kick(plan.machine.id)
        metrics.reaper_actions.labels(plan.trigger).inc()

    async def act(self, plans: list[Plan]) -> dict[str, object]:
        actions, stale = [], 0
        for plan in plans:
            if not (asked := self.asked(plan)):
                continue
            machine, operation = asked
            submit = partial(
                Transaction.submit, read=plan.machine, row=machine, operation=operation
            )
            if not await self._store.write(submit, partial(self.acted, plan)):
                stale += 1
                continue
            actions.append({
                "machineId": plan.machine.id, "operationId": operation.id,
                "type": plan.kind, "trigger": plan.trigger,
            })  # fmt: skip
        return {"actions": actions, "staleWrites": stale}

    async def reap(self) -> dict[str, object]:
        return await self.act(self.look())

    async def purge(self) -> None:
        now = self._now()

        def purge(tx) -> None:
            tx.purge_idempotency(now)
            tx.purge_tombstones(now)

        await self._store.write(purge)

    async def trim(self) -> int:
        """Trim history in small commits so requests can use the writer between
        batches. The audit pass also persists buffered entries.
        """
        gone = 0
        for _ in range(TRIM_BATCHES):
            trim = partial(Transaction.trim_events, now=self._now())
            went = await self._store.write(trim)
            gone += went
            if not went:
                break
            await asyncio.sleep(0)
        for _ in range(TRIM_BATCHES):
            now, after = self._now(), self._operations_after
            trim = partial(Transaction.trim_operations, now=now, after=after)
            went, self._operations_after = await self._store.write(trim)
            gone += went
            if not self._operations_after:
                break
            await asyncio.sleep(0)
        for _ in range(TRIM_BATCHES):
            went = await self._store.write(
                partial(Transaction.trim_tokens, now=self._now())
            )
            gone += went
            if not went:
                break
            await asyncio.sleep(0)
        return gone + await self._store.keep_noted()

    async def run(self) -> None:
        purge_at = None
        while True:
            try:
                now = self._now()
                if purge_at is None or now >= purge_at:
                    await self.purge()
                    purge_at = now + PURGE_EVERY
                await self.trim()
                await self.reap()
            except Exception:
                logging.exception("a reaper tick failed")
            await self._sleep(TICK_SECONDS)
