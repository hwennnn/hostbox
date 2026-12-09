import asyncio
import functools
import sqlite3
import threading
import tracemalloc
from contextlib import closing, suppress
from dataclasses import replace
from datetime import timedelta

import pytest
from test_audit_retention import entry, kept

from hostbox.engine.reaper import Reaper
from hostbox.store.store import AUDIT_HELD_BYTES, Store, Transaction

FAIL = "CREATE TRIGGER fail BEFORE INSERT ON audit BEGIN SELECT RAISE(ABORT, 'no'); END"


def run(test):
    return functools.wraps(test)(lambda *args, **kw: asyncio.run(test(*args, **kw)))


async def tick(store) -> None:
    """The reaper's trim, which writes what the trail holds."""
    with suppress(sqlite3.Error):
        await Reaper(store, None, None).trim()


def blocked(store) -> threading.Event:
    """Holds the writer thread until the event is set."""
    entered, release = threading.Event(), threading.Event()
    store._writer.submit(lambda: (entered.set(), release.wait(15)))
    entered.wait()
    return release


def held(store) -> int:
    return len(store._noted) + len(store._writing.rows)


@pytest.fixture
def order(monkeypatch) -> list:
    """The size of each batch the trail writes, in order."""
    seen, keep = [], Transaction.keep_audit

    def counted(tx, rows, now):
        seen.append(len(rows))
        return keep(tx, rows, now)

    monkeypatch.setattr(Transaction, "keep_audit", counted)
    return seen


@run
async def test_a_batch_that_fails_is_held_and_written_by_the_next_tick(tmp_path):
    with closing(Store(tmp_path / "db")) as store:
        with store.records() as tx:
            tx._conn.execute(FAIL)
        store.note(entry(0, timedelta()))
        await tick(store)
        assert kept(store) == []
        with store.records() as tx:
            tx._conn.execute("DROP TRIGGER fail")
        await tick(store)
        assert kept(store) == [1]


@run
async def test_a_failure_after_its_commit_writes_a_batch_once(tmp_path, monkeypatch):
    store, wrote = Store(tmp_path / "db"), Store._wrote

    def failing(self, promised):
        wrote(self, promised)
        raise RuntimeError("after COMMIT, as when a checkpoint cannot be asked for")

    monkeypatch.setattr(Store, "_wrote", failing)
    store.note(entry(0, timedelta()))
    await store.keep_noted()
    assert kept(store) == [1] and not store._noted  # not held to be written again
    store.note(entry(0, timedelta()))
    store.close()  # whose commit fails after it too
    monkeypatch.undo()
    with closing(Store(tmp_path / "db")) as store:
        assert kept(store) == [1, 2]


@run
async def test_a_blocked_writer_holds_one_batch_and_drops_the_oldest(tmp_path, order):
    with closing(Store(tmp_path / "db")) as store:
        release = blocked(store)
        for _ in range(20_000):
            store.note(entry(0, timedelta()))
        await asyncio.sleep(0)
        assert store._writer._work_queue.qsize() <= 1  # one batch, not twenty
        assert held(store) == 10_000 == store.lost
        lifecycle = store.submit(lambda tx: order.append("lifecycle"))
        release.set()
        await asyncio.wrap_future(lifecycle)
        assert order[:2] == [1000, "lifecycle"]  # behind one batch, not twenty
        await tick(store)
        assert len(kept(store)) == 10_000


@run
async def test_the_text_held_is_bounded_too(tmp_path):
    """A 4096-byte command with an emoji is held at 4 bytes a character."""
    with closing(Store(tmp_path / "db")) as store:
        release = blocked(store)
        tracemalloc.start()
        for n in range(3000):
            store.note(replace(entry(0, timedelta()), command=f"😀{n:04092d}"))
        took, _ = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        release.set()
        assert took < 35 * 2**20 and store._bytes <= AUDIT_HELD_BYTES
        assert held(store) == 3000 - store.lost
        await tick(store)
        assert len(kept(store)) == 3000 - store.lost


@run
async def test_entries_noted_during_a_batch_wait_for_the_tick(tmp_path, order):
    with closing(Store(tmp_path / "db")) as store:
        release = blocked(store)
        for _ in range(1005):
            store.note(entry(0, timedelta()))
            await asyncio.sleep(0)
        release.set()
        await asyncio.wrap_future(store.submit(lambda tx: None))
        await asyncio.sleep(0.1)
        assert order == [1000]  # not a commit for each entry that came meanwhile
        await tick(store)
        assert order == [1000, 5] and len(kept(store)) == 1005


@run
async def test_a_batch_in_flight_is_shown_until_a_read_sees_its_rows(tmp_path):
    with closing(Store(tmp_path / "db")) as store:
        store.note(entry(0, timedelta())), store.note(entry(0, timedelta()))
        release = blocked(store)
        keeping = asyncio.ensure_future(store.keep_noted())
        while not store._writing.rows:
            await asyncio.sleep(0)  # the batch is asked for, and waits on the writer
        with store.read() as tx:
            assert [row.seq for row in store.held(tx)] == [2, 1]
        assert kept(store) == []
        release.set()
        store._writer.submit(lambda: None).result()  # committed; the loop not told
        with store.read() as tx:
            assert list(store.held(tx)) == [] and len(store._writing.rows) == 2
        await keeping
        assert kept(store) == [1, 2]


@run
async def test_an_entry_keeps_the_seq_it_was_shown_with_when_an_older_one_is_dropped(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("hostbox.store.store.AUDIT_HELD", 3)
    with closing(Store(tmp_path / "db")) as store:

        def shown():
            with store.read() as tx:
                return [(row.seq, row.call) for row in store.held(tx)]

        for n in range(3):
            store.note(replace(entry(0, timedelta()), call=f"c{n}"))
        assert shown() == [(3, "c2"), (2, "c1"), (1, "c0")]
        store.note(replace(entry(0, timedelta()), call="c3"))
        assert shown() == [(4, "c3"), (3, "c2"), (2, "c1")] and store.lost == 1
        await tick(store)
        assert kept(store) == [2, 3, 4]  # the gap at 1 is the entry lost
