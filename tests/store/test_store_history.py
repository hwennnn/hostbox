import asyncio
import re
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from test_store import NOW, ROOMY, idempotency, machine, operation

from hostbox.api.dashboard import at_work
from hostbox.api.watch import seen
from hostbox.domain.types import Exec, Slot
from hostbox.engine.reaper import Reaper
from hostbox.engine.reconciler import Reconciler
from hostbox.runtime.base import Capabilities, DiskInfo
from hostbox.store.store import Store

LIVE = "m_live"


def connections(store: Store) -> list:
    return [store._conn, store._reader, store._records]


def steps(store: Store, call) -> int:
    """SQLite virtual machine instructions the call runs on any of the store's
    connections: rows read, not seconds."""
    count = [0]

    def tick():
        count[0] += 1

    for conn in connections(store):
        conn.set_progress_handler(tick, 1)
    try:
        call()
    finally:
        for conn in connections(store):
            conn.set_progress_handler(None, 1)
    return count[0]


def with_history(path, deleted: int) -> Store:
    store = Store(path)
    with store.transaction() as tx:
        for n in range(deleted):
            id = f"m_{n:05}"
            tx.insert_machine(replace(machine(id), state="deleted", token_id="t_old"))
            for kind in ("create", "delete"):
                done = operation(f"op_{kind}_{id}", machine_id=id, type=kind)
                tx.insert_operation(replace(done, state="succeeded"))
            tx.remember(idempotency(f"k_{id}"))
            ran = Exec(id=f"x_{id}", machine_id=id, command="true", exit_code=0,
                       timed_out=False, duration_ms=1, started_at=NOW)  # fmt: skip
            tx.begin_exec(ran)
        live = replace(machine(LIVE), state="creating", desired_state="running",
                       token_id="t_live")  # fmt: skip
        tx.insert_machine(live)
        tx.insert_operation(operation("op_live", machine_id=LIVE, type="create"))
    return store


def in_tx(store: Store, read):
    def call():
        with store.transaction() as tx:
            read(tx)

    return call


def deep(tx) -> int:
    return tx.position("operations", "op_delete_m_00005")


READS = {
    "machine_by_ref id": lambda tx: tx.machine_by_ref(LIVE),
    "machine_by_ref name": lambda tx: tx.machine_by_ref("m-live"),
    "last_run": lambda tx: tx.last_run(LIVE),
    "waiting_on": lambda tx: tx.waiting_on(LIVE),
    "count_wanting": lambda tx: tx.count_wanting(),
    "live_machines": lambda tx: tx.live_machines(),
    "machine_page": lambda tx: tx.machine_page(None, [], None, 50),
    "operation_page of a machine": lambda tx: tx.operation_page(LIVE, None, None, 50),
    "machine_page of a token": lambda tx: tx.machine_page(
        None, [], None, 50, mine="t_live"
    ),
    "operation_page of a token with history": lambda tx: tx.operation_page(
        None, None, None, 10, mine="t_old"  # a full page at either size
    ),
    "operation_page of a token whose machines others outnumber": lambda tx: (
        tx.operation_page(None, None, None, 10, mine="t_live")
    ),
    "operation_page of that token by a state it has none in": lambda tx: (
        tx.operation_page(None, "succeeded", None, 10, mine="t_live")
    ),
    "operation_page of a token from a cursor at its oldest rows": lambda tx: (
        tx.operation_page(None, None, deep(tx), 10, mine="t_old")
    ),
    "operation_page of every token from that cursor": lambda tx: (
        tx.operation_page(None, None, deep(tx), 10)
    ),
    "operation_page of one machine of that token": lambda tx: tx.operation_page(
        "m_00000", None, None, 50, mine="t_old"
    ),
    "operation_page of a machine of its token": lambda tx: tx.operation_page(
        LIVE, None, None, 50, mine="t_live"
    ),
    "operation_page of queued ones": lambda tx: (
        tx.operation_page(None, "queued", None, 50)
    ),
    "operation_page of running ones, when none are": lambda tx: (
        tx.operation_page(None, "running", None, 50)
    ),
    "operation_page of queued ones of a token with history": lambda tx: (
        tx.operation_page(None, "queued", None, 50, mine="t_old")
    ),
    "open_execs": lambda tx: tx.open_execs(),
    "the newest exec": lambda tx: tx.execs(LIVE, limit=1),
    "purge with nothing old": lambda tx: (
        tx.purge_idempotency(NOW), tx.purge_tombstones(NOW)
    ),
}


@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
def test_a_read_on_the_hot_path_costs_the_same_after_many_deletes(tmp_path, read):
    with closing(with_history(tmp_path / "few", 10)) as few:
        small = steps(few, in_tx(few, read))
    with closing(with_history(tmp_path / "many", 2000)) as many:
        big = steps(many, in_tx(many, read))
    assert big <= small + 200, (small, big)


def test_a_reaper_pass_costs_the_same_after_many_deletes(tmp_path):
    def look(store):
        converger = SimpleNamespace(draining=False)
        reaper = Reaper(store, None, converger, now=lambda: NOW)
        return lambda: reaper.look()

    with closing(with_history(tmp_path / "few", 10)) as few:
        small = steps(few, look(few))
    with closing(with_history(tmp_path / "many", 2000)) as many:
        big = steps(many, look(many))
    assert big <= small + 200, (small, big)


class Listing:
    """A runtime that lists disks, and runs `during` while it lists."""

    def __init__(self, *disks, during=lambda: None):
        self.disks, self.during = disks, during

    async def list_disks(self):
        self.during()
        return [DiskInfo(id, 1) for id in self.disks]

    async def list_instances(self):
        return []

    list_images = list_snapshots = list_foreign = list_instances


def reconciler(store, runtime=None) -> Reconciler:
    converger = SimpleNamespace(saving=set())
    return Reconciler(store, runtime or Listing(), converger, now=lambda: NOW)


def test_a_reconciler_look_costs_the_same_after_many_deletes(tmp_path):
    def look(store):
        return lambda: asyncio.run(reconciler(store)._look())

    with closing(with_history(tmp_path / "few", 10)) as few:
        small = steps(few, look(few))
    with closing(with_history(tmp_path / "many", 2000)) as many:
        big = steps(many, look(many))
    assert big <= small + 200, (small, big)


def test_a_disk_left_by_a_machine_deleted_before_the_look_breaks_i10(tmp_path):
    with closing(with_history(tmp_path / "db", 10)) as store:
        seen = asyncio.run(reconciler(store, Listing("m_00003"))._look())
        assert seen.violations()["I10"] == 1


def test_a_machine_deleted_or_made_during_the_listing_is_not_judged(tmp_path):
    with closing(with_history(tmp_path / "db", 10)) as store:

        def churn():
            with store.transaction() as tx:
                live = tx.machine(LIVE)
                tx.write_machine(replace(live, state="deleted"))
                tx.insert_machine(replace(machine("m_new"), state="deleted"))

        listing = Listing(LIVE, "m_new", during=churn)
        seen = asyncio.run(reconciler(store, listing)._look())
        assert seen.violations()["I10"] == 0


def test_a_machine_made_and_deleted_after_a_purge_is_not_judged(tmp_path):
    """The purge removes the newest row, and a machine made during the listing
    must not take a place that the first read had already counted."""
    with closing(Store(tmp_path / "db")) as store:
        with store.transaction() as tx:
            tx.insert_machine(replace(machine("m_old"), state="deleted"))

        def churn():
            with store.transaction() as tx:
                tx.purge_tombstones(NOW + timedelta(days=8))
                tx.insert_machine(replace(machine("m_new"), state="running"))
            with store.transaction() as tx:
                tx.write_machine(replace(tx.machine("m_new"), state="deleted"))

        seen = asyncio.run(reconciler(store, Listing("m_new", during=churn))._look())
        assert seen.violations()["I10"] == 0


def pool_of(store: Store) -> SimpleNamespace:
    reconciler = SimpleNamespace(violations=Counter())
    return SimpleNamespace(
        store=store, host=SimpleNamespace(budget=ROOMY), reconciler=reconciler,
        now=lambda: datetime.now(UTC),
    )  # fmt: skip


def test_a_pool_read_costs_the_same_after_many_deletes(tmp_path):
    """The dashboard reads it every 5 seconds, and a scraper reads /metrics."""
    with closing(with_history(tmp_path / "few", 10)) as few:
        small = steps(few, lambda: seen(pool_of(few)))
    with closing(with_history(tmp_path / "many", 2000)) as many:
        big = steps(many, lambda: seen(pool_of(many)))
    assert big <= small + 200, (small, big)


def ran(number: int, machine_id: str, code: int | None = 0) -> Exec:
    """Its clock runs against its id, which alone orders the records."""
    return Exec(
        id=f"ex_{number:04}", machine_id=machine_id, command=f"c{number}",
        exit_code=code, timed_out=False, duration_ms=1,
        started_at=NOW - timedelta(seconds=number),
    )  # fmt: skip


def shown(store: Store, id: str) -> dict[str, object]:
    """The machine as the dashboard's row and its own page show it."""
    caps = Capabilities(False, False, False, False, 0)
    state = SimpleNamespace(
        runtime=SimpleNamespace(capabilities=lambda: caps, kind="fake"),
        converger=SimpleNamespace(draining=False),
        sampler=SimpleNamespace(samples={}), controls={}, templates=[],
    )  # fmt: skip
    with store.read() as tx:
        return at_work(state, tx, tx.machine(id), {}, NOW)


def test_a_dashboard_row_costs_the_same_however_many_commands_ran(tmp_path):
    with closing(Store(tmp_path / "db")) as store:
        with store.transaction() as tx:
            for id in ("m_few", "m_many"):
                tx.insert_machine(machine(id))
            tx.begin_exec(ran(0, "m_few"))
            for number in range(1, 201):
                tx.begin_exec(ran(number, "m_many"))
        few = steps(store, lambda: shown(store, "m_few"))
        many = steps(store, lambda: shown(store, "m_many"))
    assert many <= few + 20, (few, many)


def test_a_dashboard_row_shows_the_newest_command_of_its_own_machine(tmp_path):
    with closing(Store(tmp_path / "db")) as store:
        with store.transaction() as tx:
            for id in ("m_a", "m_b", "m_none"):
                tx.insert_machine(machine(id))
            for row in (ran(3, "m_a", 7), ran(1, "m_a"), ran(2, "m_b"),
                        ran(4, "m_b", None)):  # fmt: skip
                tx.begin_exec(row)
        assert shown(store, "m_a")["exec"] == ("c3", 7)
        assert shown(store, "m_b")["exec"] == ("c4", None)
        assert shown(store, "m_none")["exec"] == []


def test_a_tombstone_that_holds_a_slot_still_breaks_i5(tmp_path):
    with closing(with_history(tmp_path / "db", 10)) as store:
        with store.transaction() as tx:
            held = Slot(machine_id="m_00003", instance_id="i_1", vcpus=1, mem_mib=512,
                        acquired_at=NOW)  # fmt: skip
            tx.acquire_slot(held, ROOMY)
        assert seen(pool_of(store)).violations["I5"] == 1


def test_a_pool_read_looks_up_only_the_machines_that_are_not_live(tmp_path):
    """A slot or an operation can name a tombstone or a machine with no row. Those
    are looked up by id, in id order, and the live ones were read already."""
    with closing(with_history(tmp_path / "db", 10)) as store:
        with store.transaction() as tx:
            for id in ("m_run_1", "m_run_2"):
                tx.insert_machine(replace(machine(id), state="running"))
            for id in ("m_run_2", "m_run_1", "m_gone_slot", "m_00007", "m_00003"):
                held = Slot(machine_id=id, instance_id=f"i_{id}", vcpus=1, mem_mib=512,
                            acquired_at=NOW)  # fmt: skip
                tx.acquire_slot(held, ROOMY)
            for id in ("m_00005", "m_gone_op"):
                tx.insert_operation(operation(f"op_{id}", machine_id=id))
        ran = []
        store._reader.set_trace_callback(ran.append)
        found = seen(pool_of(store))
        store._reader.set_trace_callback(None)
    by_id = [sql for sql in ran if sql.startswith("SELECT * FROM machines WHERE id")]
    looked_up = [sql.split("'")[1] for sql in by_id]
    assert looked_up == ["m_00003", "m_00005", "m_00007", "m_gone_op", "m_gone_slot"]
    ids = [m.id for m in found.machines]
    assert ids == [LIVE, "m_run_1", "m_run_2", "m_00003", "m_00005", "m_00007"]
    assert found.violations == {"I5": 2, "I6": 1}


BIG = ("machines", "operations", "idempotency", "execs", "events")
PARTIAL = (
    "machines_live_name", "operations_one_active", "machines_deleted_at", "execs_open"
)
SCAN = re.compile(r"SCAN (\w+)(?: USING (?:COVERING )?INDEX (\w+))?")


def test_no_read_on_the_hot_path_scans_a_table_that_grows_with_history(tmp_path):
    """A scan of a whole table, or of an index of every row, costs what history
    holds; a scan of a partial index costs only the rows it keeps."""
    with closing(with_history(tmp_path / "db", 2000)) as store:
        ran = set()
        for conn in connections(store):
            conn.set_trace_callback(ran.add)
        for read in READS.values():
            in_tx(store, read)()
        seen(pool_of(store))
        for conn in connections(store):
            conn.set_trace_callback(None)
        scans = []
        for sql in ran - {"BEGIN", "BEGIN IMMEDIATE", "COMMIT", "ROLLBACK"}:
            for *_, line in store._reader.execute(f"EXPLAIN QUERY PLAN {sql}"):
                found = SCAN.fullmatch(line)
                if found and found[1] in BIG and found[2] not in PARTIAL:
                    scans.append((line, sql))
        assert not scans
