"""Compare runtime inventory with stored intent and recover interrupted work."""

import asyncio
import errno
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from itertools import chain
from math import inf
from time import monotonic
from typing import NamedTuple
from uuid import uuid4

from hostbox.domain import types as t
from hostbox.domain.errors import MachineErrorCode as Why
from hostbox.domain.invariants import on_host
from hostbox.domain.lifecycle import (
    LOST_ALONE,
    LOST_WITH_HOST,
    disk_found,
    repaired,
    request,
    with_error,
)
from hostbox.domain.types import MachineState as S
from hostbox.engine.converger import Converger
from hostbox.runtime import base
from hostbox.store.store import Store

TICK_SECONDS = 15
FIRST_LOOK_RETRY_SECONDS = 1
FIRST_LOOK_WAIT_SECONDS = 25
MEASURE_EVERY = timedelta(minutes=5)
MOVE_AGAIN = timedelta(hours=1)  # after a move into the pool failed
HOLDS_NO_SLOT = t.RESTING_STATES - {S.RUNNING}
HAS_A_DISK = (S.RUNNING, S.STOPPED, S.SUSPENDED)
HAD_A_GUEST = (S.RUNNING, S.STOPPING, S.SUSPENDING)
TAIL = 300
RENEW_LEASE = base.ExecSpec(
    ["/usr/bin/touch", "/run/hostbox/lease"], "/", {}, None, "init", 10
)


class _Read(NamedTuple):
    machines: dict[t.MachineId, t.Machine]
    slots: dict[t.MachineId, t.Slot]
    busy: set[t.MachineId]
    snapshots: dict[t.SnapshotId, t.SnapshotState]
    last_machine: int


class _Listed(NamedTuple):
    instances: list[base.InstanceStatus]
    disks: list[base.DiskInfo]
    images: list[base.ImageInfo]
    snapshots: list[base.SnapshotInfo]
    foreign: list[base.ForeignInfo]


class _Tick(NamedTuple):
    """The listing sits between two reads, so a row that is the same in both, with no
    operation, is one the listing speaks for. A slot row comes before its instance and
    goes after it, so an instance neither read names has no slot and never will."""

    before: _Read
    listed: _Listed
    after: _Read

    def busy(self) -> set[t.MachineId]:
        return self.before.busy | self.after.busy

    def settled(self) -> list[t.Machine]:
        rows, busy = self.after.machines, self.busy()
        return [
            m for m in self.before.machines.values()
            if m.id not in busy and rows.get(m.id) == m
        ]  # fmt: skip

    def named(self) -> set[t.InstanceId]:
        slots = [*self.before.slots.values(), *self.after.slots.values()]
        return {slot.instance_id for slot in slots}

    def rows_of(self, id: t.MachineId) -> list[t.Machine]:
        found = self.before.machines.get(id), self.after.machines.get(id)
        return [row for row in found if row]

    def orphans(self) -> dict[str, list[str]]:
        disks = {disk.machine_id for disk in self.listed.disks}
        held = [id for id in disks if self._holds_a_disk(id)]
        rows = self.before.snapshots.keys() | self.after.snapshots.keys()
        return {
            "disks": sorted(disks.difference(held)),
            "snapshots": sorted({s.snapshot_id for s in self.listed.snapshots} - rows),
        }

    def held_by(self, orphans: dict, use: dict[str, int]) -> dict[str, int]:
        """A snapshot's bytes from the listing, a disk's as last measured."""
        sizes = {s.snapshot_id: s.size_bytes for s in self.listed.snapshots}
        held = {id: use.get(id, 0) for id in orphans["disks"]}
        return held | {id: sizes[id] for id in orphans["snapshots"]}

    def gone(self) -> set[t.SnapshotId]:
        """Ready at both reads and not listed whole between them: removed outside
        hostbox. A removal cut short leaves a seal, listed as an orphan or a row in
        deleting, which the sweep retries; neither is ready, so neither is gone."""
        was, now = self.before.snapshots, self.after.snapshots
        ready = t.SnapshotState.READY
        kept = {id for id, state in was.items() if state is now.get(id) is ready}
        return kept - {s.snapshot_id for s in self.listed.snapshots if s.complete}

    def _holds_a_disk(self, id: t.MachineId) -> bool:
        return any(row.state is not S.DELETED for row in self.rows_of(id))

    def went_together(self, before: set[t.InstanceId]) -> set[t.InstanceId]:
        """Every guest that ran at the first read, if all are gone, as after a reboot
        or an engine restart, with those of an earlier one that rows still name."""
        rows = self.before.machines.values()
        ran = {m.instance_id for m in rows if m.state in HAD_A_GUEST and m.instance_id}
        up = {i.instance_id for i in self.listed.instances if i.phase != "exited"}
        if ran & up:
            return before & ran  # Only losses already attributed to a host restart.
        return ran

    def violations(self) -> Counter[str]:
        listed, busy = self.listed, self.busy()
        slots = [*self.before.slots.values(), *self.after.slots.values()]
        return on_host(
            self.settled(),
            [
                (i.machine_id, i.instance_id) for i in listed.instances
                if i.machine_id not in busy
            ],
            {(slot.machine_id, slot.instance_id) for slot in slots},
            {disk.machine_id for disk in listed.disks if disk.complete},
            {image.machine_id: image.run for image in listed.images},
        )  # fmt: skip


class Reconciler:
    """Repair drift only when database reads agree across a runtime listing."""

    def __init__(
        self, store: Store, runtime: base.Runtime, converger: Converger, *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:  # fmt: skip
        self._store = store
        self._runtime = runtime
        self._converger = converger
        self._now = now
        self._sleep = sleep
        self._ticking = asyncio.Lock()
        self._logged: set[tuple[str, str]] = set()
        self._unrenewed: dict[t.InstanceId, str] = {}
        self.measured_at: datetime | None = None
        self.disk_use: dict[str, int] = {}
        self.snapshot_use: dict[str, int] = {}
        self.template_use: dict[str, int] = {}
        self._removed: set[str] = set()
        self.stuck: set[str] = set()  # snapshots whose removal failed
        converger.disk_removed = self._forget
        converger.snapshot_retired = self._sweep_soon
        self._sweeps: set[asyncio.Task[None]] = set()
        self.ticked_at: datetime | None = None
        self.violations: Counter[str] = Counter()
        self.orphans = {"disks": 0, "snapshots": 0, "foreign": 0, "bytes": 0}
        self.gone: set[t.SnapshotId] = set()
        self.freed: set[t.SnapshotId] = set()  # gone, and the host holds none of it
        self.first_look = asyncio.Event()
        self.unlisted: str | None = None
        self._give_up, self._unrepaired = 0.0, False
        self._went: set[t.InstanceId] = set()
        self.reclaiming: dict[tuple[str, str], float] = {}
        self.moving: asyncio.Task[None] | None = None
        self.unmoved: dict[str, tuple[datetime, str, str]] = {}  # when, why, its code
        self.unpooled: set[str] = set()  # outside the pool at the last listing

    @property
    def disk_use_bytes(self) -> int:
        kept = self.disk_use, self.snapshot_use, self.template_use
        return sum(sum(use.values()) for use in kept)

    @property
    def template_bytes(self) -> int:
        return sum(self.template_use.values())

    def _forget(self, id: str) -> None:
        """A listing or a measurement under way can still name what this removed."""
        self._removed.add(id)
        self.disk_use.pop(id, None)
        self.snapshot_use.pop(id, None)
        self.template_use.pop(id, None)

    def _read(self) -> _Read:
        with self._store.read() as tx:
            return _Read(
                {m.id: m for m in tx.machines_at_work()},
                {s.machine_id: s for s in tx.slots()},
                {o.machine_id for o in tx.active_operations()},
                {s.id: s.state for s in tx.snapshots()},
                tx.last_machine(),
            )

    def _with_tombstones(self, before: _Read, listed: _Listed, after: _Read):
        """Each read leaves out idle tombstones, so it costs no more as deletes
        pile up. A tombstone the listing names, whose row was there at the first
        read but not live, was a tombstone then, and is the same in both reads."""
        named = chain(listed.instances, listed.disks, listed.images)
        ids = {item.machine_id for item in named} - before.machines.keys()
        with self._store.read() as tx:
            rows = {m.id: m for m in tx.tombstones(ids, before.last_machine)}
        return (
            before._replace(machines=rows | before.machines),
            after._replace(machines=rows | after.machines),
        )

    async def _list(self) -> _Listed:
        runtime = self._runtime
        return _Listed(
            await runtime.list_instances(), await runtime.list_disks(),
            await runtime.list_images(), await runtime.list_snapshots(),
            await runtime.list_foreign(),
        )  # fmt: skip

    async def _look(self) -> _Tick:
        before = self._read()
        listed = await self._list()
        before, after = self._with_tombstones(before, listed, self._read())
        return _Tick(before, listed, after)

    async def tick(self, measure: bool = False) -> dict[str, object]:
        """Renew guest leases, repair drift and report what remains unclaimed."""
        async with self._ticking:
            began = monotonic()
            await self._renew_leases()
            self._removed.clear()
            looked = self._now()
            seen = await self._look()
            self.gone = seen.gone()
            held = {s.snapshot_id: s.size_bytes for s in seen.listed.snapshots}
            self.freed = {id for id in self.gone if not held.get(id)}
            self.violations = seen.violations()
            destroyed = await self._destroy_orphans(seen)
            await self._drop_stray_slots(seen)
            repairs = await self._repair_machines(seen)
            # Requests wait while a row still says what the host no longer has,
            # but not for ever: after the wait, the next ticks finish the repair.
            await self._count_templates()
            self._give_up = self._give_up or monotonic() + FIRST_LOOK_WAIT_SECONDS
            if not self._unrepaired or monotonic() >= self._give_up:
                self.first_look.set()
            repairs += await self._drop_stray_images(seen)
            await self.sweep_snapshots()
            self._move_soon(seen)
            await self._measure(seen, measure, looked)
            orphans = seen.orphans()
            await self._log_once(orphans, seen.listed.foreign)
            counts = {kind: len(names) for kind, names in orphans.items()}
            held = sum(seen.held_by(orphans, self.disk_use).values())
            self.orphans = counts | {"foreign": len(seen.listed.foreign), "bytes": held}
            self.ticked_at = self._now()
            self._converger.metrics.reconcile.observe(monotonic() - began)
            foreign = [
                {"kind": f.kind, "name": f.name, "installId": f.install_id}
                for f in seen.listed.foreign
            ]
            return {
                "repairs": repairs, "orphans": {"instances": destroyed, **orphans},
                "foreign": foreign,
            }  # fmt: skip

    def _sweep_soon(self) -> None:
        task = asyncio.create_task(self.sweep_snapshots())
        self._sweeps.add(task)
        task.add_done_callback(self._sweeps.discard)

    async def sweep_snapshots(self) -> None:
        """A row in deleting is an order, not an orphan: rule I17 does not cover it.
        It waits out a copy still running, which would seal after a sweep."""
        with self._store.read() as tx:
            rows = tx.snapshots()
        deleting = {s.id for s in rows if s.state is t.SnapshotState.DELETING}
        if doomed := sorted(deleting - self._converger.saving):
            await self._store.flush()  # The order outlives a power loss.
        for id in doomed:
            try:
                await self._runtime.remove_snapshot(id)
            except (base.DiskBusy, base.RuntimeUnavailable):
                self.stuck.add(id)
                continue
            self._forget(id)
            await self._store.write(lambda tx, id=id: tx.drop_snapshot(id))
            self.stuck.discard(id)
        self.stuck &= deleting

    def _move_soon(self, seen: _Tick) -> None:
        busy = self.moving and not self.moving.done()
        if busy or not hasattr(self._runtime, "pool_snapshot"):
            return
        now, ready = self._now(), t.SnapshotState.READY
        rows = {id for id, state in seen.after.snapshots.items() if state is ready}
        whole = {s.snapshot_id for s in seen.listed.snapshots if s.complete}
        due = {id for id in rows & whole if self.unmoved.get(id, (now,))[0] <= now}
        if due:
            self.moving = asyncio.create_task(self._move(due))

    async def _move(self, due: set[str]) -> None:
        try:
            unpooled = await self._runtime.unpooled()
        except base.RuntimeUnavailable as why:
            return logging.warning("cannot list snapshots outside the pool: %s", why)
        self.unmoved = {id: kept for id, kept in self.unmoved.items() if id in unpooled}
        self.unpooled = set(unpooled)
        for id in sorted(due.intersection(unpooled)):
            self.unmoved.pop(id, None)  # moving now: it waits, and has not failed
            try:
                moved = await self._runtime.pool_snapshot(id)
            except (base.DiskBusy, base.RuntimeUnavailable, OSError) as why:
                full = isinstance(why, OSError) and why.errno == errno.ENOSPC
                code = "no_room" if full else getattr(why, "code", "other")
                self.unmoved[id] = (self._now() + MOVE_AGAIN, str(why), code)
                said = "snapshot %s stays out of the pool, where a prune can take it"
                logging.warning(f"{said}, and is tried in an hour: %s", id, why)
            else:
                if moved:  # not when it was left to wait, as a restore reading it is
                    self.unpooled.discard(id)

    async def _measure(self, seen: _Tick, asked: bool, looked: datetime) -> None:
        """Snapshot sizes are the tick's listing, so the measurement began then."""
        now = self._now()
        if not asked and self.measured_at and now < self.measured_at + MEASURE_EVERY:
            return
        try:
            use = await self._runtime.measure_disks()
        except base.RuntimeUnavailable as why:
            logging.warning("cannot measure the disks: %s", why)
            return
        self.measured_at = looked
        sizes = {s.snapshot_id: s.size_bytes for s in seen.listed.snapshots}
        self.disk_use = {k: v for k, v in use.items() if k not in self._removed}
        self.snapshot_use = {k: v for k, v in sizes.items() if k not in self._removed}
        for machine in seen.settled():
            over = use.get(machine.id, 0) > machine.disk_gib * 2**30
            if over and machine.last_error_code is not Why.DISK_OVER_LIMIT:
                row = with_error(machine, Why.DISK_OVER_LIMIT, now)
                await self._store.write(lambda tx, row=row: tx.write_machine(row))

    async def _count_templates(self) -> None:
        """Every tick, since a build adds a root between measurements."""
        if not self._runtime.templates_in_data:
            return
        listed = await self._runtime.list_templates()
        roots = {f"{x.id}@{x.version}": x.bytes for x in listed if x.id != "base"}
        gone = self._removed
        self.template_use = {k: v for k, v in roots.items() if v and k not in gone}

    async def _ready(self) -> list[t.InstanceId]:
        guests = await self._runtime.list_instances()
        return [i.instance_id for i in guests if i.phase == "ready"]

    async def _renew_leases(self) -> None:
        """A guest that stopped being ready since the listing is stopping, suspending,
        or gone, and its failed renewal says nothing. One still ready warns once for
        each cause, until a renewal succeeds. A running machine's guest listed
        `starting`, as a Docker guest whose proxy image did not build, is renewed too,
        and says nothing, so it runs on until it is ready again."""
        guests = await self._runtime.list_instances()
        ready = [i.instance_id for i in guests if i.phase == "ready"]
        running = {m.instance_id for m in self._read().machines.values()
                   if m.state is S.RUNNING}  # fmt: skip
        kept = [i.instance_id for i in guests
                if i.phase == "starting" and i.instance_id in running]  # fmt: skip
        said = await asyncio.gather(*map(self._renew, ready + kept))
        if ready:
            await self._runtime.set_clocks()
        said = said[: len(ready)]  # a kept guest's failure says nothing
        failed = {id: why for id, why in zip(ready, said, strict=True) if why}
        if failed:
            still = set(await self._ready())
            failed = {id: why for id, why in failed.items() if id in still}
        for id, why in failed.items():
            if self._unrenewed.get(id) != why:
                logging.warning("%s: %s", id, why)
        self._unrenewed = failed

    async def _renew(self, instance_id: t.InstanceId) -> str | None:
        try:
            handle = await self._runtime.exec(instance_id, RENEW_LEASE)
            stderr = b""
            async for stream, data in handle.output():
                if stream == "stderr":
                    stderr = (stderr + data[-TAIL:])[-TAIL:]
            if code := (await handle.wait()).exit_code:
                said = " ".join(stderr.decode(errors="replace").split())
                return f"renewing the lease exited {code}{': ' * bool(said)}{said}"
        except base.RuntimeUnavailable as why:
            return f"cannot renew the lease: {why}"
        return None

    async def gc(
        self, disks: bool, snapshots: bool, templates: bool | list[str] = False
    ) -> dict[str, object]:
        """The owner's act. A kind that is not named is listed and left."""
        async with self._ticking:
            gone, kept = await self._reclaim(templates) if templates else ([], [])
            orphans = (await self._look()).orphans()
            removed = {
                "disks": await self._sweep(
                    orphans["disks"] if disks else [], self._runtime.remove_disk, kept
                ),
                "snapshots": await self._sweep(
                    orphans["snapshots"] if snapshots else [],
                    self._runtime.remove_snapshot,
                    kept,
                ),
            }
            if any(removed.values()):
                at = self._now()
                await self._store.write(lambda tx: tx.append_event(at, "gc", removed))
            left = (seen := await self._look()).orphans()
            for id in {*chain(*orphans.values())} - {*chain(*left.values())}:
                self._forget(id)
            held = seen.held_by(left, self.disk_use)
            unnamed = [f"{x.id}@{x.version}" for x in await self._unnamed(True)]
            removed["templates"], left["templates"] = gone, unnamed
            return {
                "removed": removed, "orphans": left, "orphanBytes": held, "kept": kept
            }

    async def _unnamed(
        self, ids: bool | list[str], removing: bool = False
    ) -> list[t.Template]:
        """Read in a write when removing, so a create committed before is seen, and
        one after, from a listing taken before the removal ended, is refused."""
        listed = await self._runtime.list_templates()
        newest = {x.id: x for x in listed}

        def unnamed(tx) -> list[t.Template]:
            rows = [m for m in tx.machines() if m.state is not S.DELETED]
            named = {(x.template_id, x.template_version) for x in rows}
            named |= {(x.template_id, x.template_version) for x in tx.snapshots()}
            found = [
                x for x in listed
                if x.id != "base" and newest[x.id] is not x and not x.before_install
                and (x.id, x.version) not in named and (ids is True or x.id in ids)
            ]  # fmt: skip
            if removing:
                self.reclaiming |= {(x.id, x.version): inf for x in found}
            return found

        if removing:
            return await self._store.write(unnamed)
        with self._store.read() as tx:
            return unnamed(tx)

    async def _reclaim(self, ids: bool | list[str]) -> tuple[list, list]:
        found, removed, kept = await self._unnamed(ids, removing=True), [], []
        try:
            for x in found:
                try:
                    size = await self._runtime.remove_template(x.id, x.digest)
                except base.Unsupported:
                    continue
                except base.RuntimeUnavailable as why:
                    kept.append({"id": x.id, "version": x.version, "reason": str(why)})
                    continue
                removed.append({"id": x.id, "version": x.version, "bytes": size})
                self._forget(f"{x.id}@{x.version}")
        finally:
            for x in found:
                self.reclaiming[x.id, x.version] = monotonic()
        if removed:
            at = self._now()
            gone = {"templates": removed}
            await self._store.write(lambda tx: tx.append_event(at, "gc", gone))
        return removed, kept

    async def _sweep(
        self, ids: list[str], remove: Callable[[str], Awaitable[None]], kept: list
    ) -> list[str]:
        removed = []
        if ids:
            await self._store.flush()  # No row a power loss brings back names them.
        for id in ids:
            try:
                await remove(id)
            except (base.DiskBusy, base.RuntimeUnavailable) as why:
                said = str(why) if isinstance(why, base.RuntimeUnavailable) else ""
                kept.append({"id": id, "reason": said or "it is in use"})
                continue
            self._forget(id)
            removed.append(id)
        return removed

    async def _log_once(
        self, orphans: dict[str, list[str]], foreign: list[base.ForeignInfo]
    ) -> None:
        found = {("orphan_disk", id) for id in orphans["disks"]}
        found |= {("orphan_snapshot", id) for id in orphans["snapshots"]}
        found |= {("foreign", f.name) for f in foreign}
        if new := sorted(found - self._logged):
            at = self._now()

            def log(tx) -> None:
                for kind, name in new:
                    tx.append_event(at, kind, {"name": name})

            await self._store.write(log)
        self._logged = found

    async def _drop_stray_images(self, seen: _Tick) -> list[dict[str, str]]:
        repairs = []
        for image in seen.listed.images:
            id = image.machine_id
            with suppress(base.RuntimeUnavailable):
                if await self._converger.drop_stray_image(id):
                    repairs.append({"machineId": id, "repair": "image_removed"})
        return repairs

    async def _destroy_orphans(self, seen: _Tick) -> list[t.InstanceId]:
        named, busy = seen.named(), seen.busy()
        destroyed = []
        for instance in seen.listed.instances:
            id = instance.instance_id
            if id in named or instance.machine_id in busy:
                continue
            with suppress(base.RuntimeUnavailable):
                await self._runtime.destroy_instance(id)
                destroyed.append(id)
                self._converger.metrics.orphan_instances.inc()
                event = self._now(), "orphan_instance", {"instance": id}
                await self._store.write(lambda tx, e=event: tx.append_event(*e))
        return destroyed

    async def _drop_stray_slots(self, seen: _Tick) -> None:
        listed = {i.instance_id for i in seen.listed.instances}
        busy = seen.busy()
        for id, slot in seen.before.slots.items():
            row = seen.before.machines.get(id)
            same = seen.after.slots.get(id) == slot
            same = same and seen.after.machines.get(id) == row
            stray = row is None or row.state in HOLDS_NO_SLOT
            if not (same and stray) or id in busy:
                continue
            with suppress(base.RuntimeUnavailable):
                if slot.instance_id in listed:
                    await self._runtime.destroy_instance(slot.instance_id)
                await self._drop_slot(slot, row)

    async def _drop_slot(self, slot: t.Slot, read: t.Machine | None) -> bool:
        at, id = self._now(), slot.machine_id

        def drop(tx) -> bool:
            if tx.machine(id) != read:
                return False
            tx.release_slot(id, at)
            data = {"rule": "I5", "instance": slot.instance_id}
            tx.append_event(at, "invariant_repair", data, id)
            return True

        return await self._store.write(drop, self._admit)

    async def _repair_machines(self, seen: _Tick) -> list[dict[str, str]]:
        repairs, again, self._unrepaired = [], [], False
        self._went = seen.went_together(self._went)
        for machine in seen.settled():
            try:
                code = await self._repair(machine, seen.listed)
            except base.RuntimeUnavailable:
                self._unrepaired = True
                continue
            if code:
                repairs.append({"machineId": machine.id, "repair": code})
            went = machine.instance_id in self._went
            self._went.discard(machine.instance_id)
            if code is Why.INSTANCE_LOST and went and machine.start_on_boot:
                again.append(machine)
        for machine in sorted(again, key=lambda m: m.created_at):
            await self._start_again(machine.id)
        return repairs

    async def _start_again(self, id: t.MachineId) -> None:
        """The ordinary start, with its admission. No slot, no start, and the
        machine says why."""
        at = self._now()

        def start(tx) -> bool:
            machine = tx.machine(id)
            made = machine and machine.start_on_boot and request(
                machine, t.OperationType.START, self._runtime.capabilities(),
                operation_id=t.OperationId(f"op_{uuid4().hex[:26]}"), now=at,
                trigger=t.OperationTrigger.RECONCILER,
            )  # fmt: skip
            if not isinstance(made, tuple):  # Changed or deleted since its repair.
                return False
            row, operation = made
            if why := self._converger.refuses(tx, row, operation):
                said = f"{machine.last_error_message} It was not started again: {why}."
                tx.write_machine(with_error(machine, Why.START_FAILED, at, said))
                return False
            return tx.submit(machine, row, operation)

        await self._store.write(start, lambda made: made and self._converger.kick(id))

    async def _repair(self, machine: t.Machine, listed: _Listed) -> str | None:
        theirs = [i for i in listed.instances if i.machine_id == machine.id]
        named = [i for i in theirs if i.instance_id == machine.instance_id]
        disks = {d.machine_id for d in listed.disks if d.complete}
        images = {i.machine_id: i.run for i in listed.images}
        lost = machine.last_error_code is Why.DISK_MISSING
        if machine.state is S.ERROR and lost and machine.id in disks:
            return await self._found(machine, images.get(machine.id))
        if machine.state in HAS_A_DISK and machine.id not in disks:
            return await self._rest(machine, theirs, S.ERROR, Why.DISK_MISSING)
        if machine.state is S.SUSPENDED and machine.id not in images:
            return await self._rest(machine, [], S.STOPPED, Why.IMAGE_MISSING)
        if machine.state is not S.RUNNING:
            return None
        said = LOST_WITH_HOST if machine.instance_id in self._went else LOST_ALONE
        if not named:
            return await self._rest(machine, [], S.STOPPED, Why.INSTANCE_LOST, said)
        if named[0].phase != "exited":
            return None
        if named[0].exit_reason == "oom":
            return await self._rest(machine, named, S.STOPPED, Why.OOM_KILLED)
        return await self._rest(machine, named, S.STOPPED, Why.INSTANCE_LOST, said)

    async def _found(self, machine: t.Machine, image: str | None) -> str | None:
        at = self._now()

        def found(tx) -> str | None:
            if not tx.repair(machine, disk_found(machine, at, image)):
                return None
            tx.append_event(at, "disk_found", {}, machine.id)
            return "disk_found"

        return await self._store.write(found, self._admit)

    async def _rest(
        self, machine: t.Machine, doomed: list[base.InstanceStatus], to: S, code: Why,
        said: str | None = None,
    ) -> Why | None:
        for instance in doomed:
            await self._runtime.destroy_instance(instance.instance_id)
        row = repaired(machine, to, code, self._now(), said)
        rest = await self._store.write(lambda tx: tx.repair(machine, row), self._admit)
        return code if rest else None

    def _admit(self, repaired: object) -> None:
        """A repair or a freed slot can let a waiter in. Run once it commits."""
        if repaired:
            self._converger.admit_soon()

    def unsure(self, machine: t.Machine) -> bool:
        """Whether the run a row records, with its clocks, went with the host."""
        return not self.first_look.is_set() or machine.instance_id in self._went

    async def looked(self) -> bool:
        """Whether a tick has compared the runtime with the rows since hostboxd
        started, waiting for one up to FIRST_LOOK_WAIT_SECONDS. Until then a row
        can say running for a guest that went with the host."""
        with suppress(TimeoutError):
            async with asyncio.timeout(FIRST_LOOK_WAIT_SECONDS):
                await self.first_look.wait()
        return self.first_look.is_set()

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except base.RuntimeUnavailable as why:
                self.unlisted = why.reason
                logging.warning("the reconciler cannot list the runtime: %s", why)
            except Exception:
                logging.exception("a reconciler tick failed")
            first = not self.first_look.is_set()
            await self._sleep(FIRST_LOOK_RETRY_SECONDS if first else TICK_SECONDS)
