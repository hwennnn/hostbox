"""Keep a rolling day of resource samples for machine metrics."""

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

from hostbox.domain import types as t
from hostbox.engine.metrics import Metrics
from hostbox.engine.reconciler import Reconciler
from hostbox.runtime import base
from hostbox.store.store import Store

TICK_SECONDS = 30
KEPT = timedelta(hours=24)


@dataclass(frozen=True)
class Sample:
    at: datetime
    stats: base.Stats
    run: datetime | None


class Sampler:
    def __init__(
        self, store: Store, runtime: base.Runtime, reconciler: Reconciler,
        metrics: Metrics, *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:  # fmt: skip
        self._store = store
        self._runtime = runtime
        self._reconciler = reconciler
        self._metrics = metrics
        self._now = now
        self.samples: dict[t.MachineId, deque[Sample]] = {}

    async def _read(self, machine: t.Machine) -> tuple[t.Machine, base.Stats] | None:
        try:
            stats = await self._runtime.stats(machine.instance_id)
        except base.RuntimeUnavailable as why:
            logging.warning("%s: no sample: %s", machine.id, why.reason)
            return None
        if stats.disk_used_bytes is None:
            used = self._reconciler.disk_use.get(machine.id)
            stats = replace(stats, disk_used_bytes=used)
        return machine, stats

    async def tick(self) -> None:
        with self._store.read() as tx:
            rows = tx.live_machines()
        running = [m for m in rows if m.state is t.MachineState.RUNNING]
        read = await asyncio.gather(*map(self._read, running))
        now, metrics = self._now(), self._metrics
        for gauge in (metrics.instance_mem, metrics.instance_cpu, metrics.disk_used):
            gauge.clear()
        for id, used in self._reconciler.disk_use.items():
            metrics.disk_used.labels(id).set(used)
        for machine, stats in filter(None, read):
            id, run = machine.id, machine.run_started_at
            self.samples.setdefault(id, deque()).append(Sample(now, stats, run))
            metrics.instance_mem.labels(id).set(stats.mem_bytes)
            metrics.instance_cpu.labels(id).set(stats.cpu_seconds)
            if stats.disk_used_bytes is not None:
                metrics.disk_used.labels(id).set(stats.disk_used_bytes)
        self._forget(now - KEPT)

    def _forget(self, before: datetime) -> None:
        for id, kept in list(self.samples.items()):
            while kept and kept[0].at < before:
                kept.popleft()
            if not kept:
                del self.samples[id]

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                logging.exception("a sampler tick failed")
            await asyncio.sleep(TICK_SECONDS)
