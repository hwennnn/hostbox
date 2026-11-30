"""SQLite appends every page a commit dirtied to the WAL, whole, and an update that
names a column rewrites that column's index entries though its value stays. No
checkpoint runs here, so the WAL only grows, by one header and one page a frame.
tests/perf/costs.toml pins the frames of each control."""

from contextlib import closing
from dataclasses import replace
from datetime import timedelta

from hostbox.store.store import Store
from tests.store.test_store import NOW, machine, operation

FRAME = 24 + 4096


def frames(store: Store) -> int:
    return store._wal.stat().st_size // FRAME


def test_an_update_writes_only_the_pages_of_what_it_changes(tmp_path):
    with closing(Store(tmp_path / "db")) as store:
        with store.transaction() as tx:
            tx.insert_machine(machine())
            tx.insert_operation(operation(state="running", phase="making_disk"))
        later = NOW + timedelta(seconds=1)
        before = frames(store)
        with store.transaction() as tx:
            op = tx.write_operation(operation(state="running", phase="launching",
                                              updated_at=later))  # fmt: skip
        assert (op.phase, op.updated_at, op.steps) == ("launching", later, ())
        assert frames(store) - before == 1  # the operations table's page alone
        before = frames(store)
        with store.transaction() as tx:
            row = tx.write_machine(replace(machine(), last_activity_at=later))
            assert tx.write_machine(replace(machine(), last_activity_at=later)) is None
            again = tx.write_machine(row)
        assert (row.last_activity_at, row.revision, again.revision) == (later, 2, 3)
        assert frames(store) - before == 1  # the machines table's page alone
