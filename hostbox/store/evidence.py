"""Whether this install has run a command in a guest, read by the installer from a
snapshot of the store. It raises on a schema it cannot read: a query that quietly
found nothing would fail every proven host on a full pool."""

import sqlite3

SELF_TEST_PREFIX = "hostbox-self-test-"
# Rows only ever get a rowid above every rowid the table holds, so a row above the
# mark taken at adoption was written here. A self-test machine that is still there
# holds a slot and never passed.
RAN_GUEST = f"""SELECT 1 FROM execs WHERE exit_code = 0 AND timed_out = 0
    AND rowid > ? AND NOT EXISTS (
        SELECT 1 FROM machines WHERE machines.id = execs.machine_id
        AND state <> 'deleted' AND name LIKE '{SELF_TEST_PREFIX}%')
    LIMIT 1"""


def held(data: sqlite3.Connection) -> int:
    """The mark to take before the store becomes this install's."""
    return data.execute("SELECT coalesce(max(rowid), 0) FROM execs").fetchone()[0]


def ran_guest(data: sqlite3.Connection, install_id: str, after: int) -> bool:
    """Counts only data that carries install_id, and execs above the mark."""
    (found,) = data.execute("SELECT install_id FROM meta").fetchone() or (None,)
    # Asked of any store, so a query the schema has left behind fails here and now.
    ran = data.execute(RAN_GUEST, (after,)).fetchone() is not None
    return ran and found == install_id
