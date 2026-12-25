"""Serialize SQLite writes and expose consistent transactional reads."""

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import sqlite3
import sys
from collections import deque
from collections.abc import Callable, Collection, Iterator, Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, contextmanager, suppress
from contextvars import ContextVar, copy_context
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from enum import EnumType
from functools import cache, partial
from pathlib import Path
from threading import Lock, RLock
from types import UnionType
from typing import Any, Literal, get_args, get_origin, get_type_hints
from uuid import uuid4

from hostbox import durable
from hostbox.domain import types as t
from hostbox.domain.admission import Waiting
from hostbox.domain.errors import HttpErrorCode
from hostbox.domain.lifecycle import overrides, supersede

SCHEMA = Path(__file__).with_name("schema.sql")
ACTIVE = "state IN ('queued', 'running')"
WANTS_A_SLOT = """operations o JOIN machines m ON m.id = o.machine_id
    WHERE o.state IN ('queued', 'running') AND m.instance_id IS NULL
    AND m.desired_state = 'running'
    AND m.state IN ('creating', 'starting', 'resuming')"""
JOINED = "AND o.phase = 'waiting_for_slot'"
QUEUE_ORDER = "o.priority = 'batch', o.enqueued_at, o.id"
ENDS_LEASES = (
    t.OperationType.STOP, t.OperationType.SUSPEND, t.OperationType.DELETE,
)  # fmt: skip
KEPT_FOR = timedelta(days=7)
EVENTS_FLOOR = timedelta(hours=24)
EVENTS_KEPT = 500_000
EVENTS_BATCH = 1000
OPERATIONS_KEPT = 100
OPERATIONS_BATCH = 1000
TOKENS_BATCH = 100
SCHEMA_VERSION = 10
STEPS_KEPT = 10  # runtime calls an operation keeps at each end of its steps
EXECS_KEPT = 200
AUDIT_FOR = timedelta(days=30)
AUDIT_KEPT = 100_000
AUDIT_BATCH = 1000  # entries a commit writes at once, and old rows it removes
HELD = "the audit trail is held unwritten: %d entries"
AFTER_COMMIT = "a batch of the audit trail committed, and what followed failed"
AUDIT_HELD = 10_000  # entries held unwritten at most
AUDIT_HELD_BYTES = 32 * 2**20  # and of their text: two batches at their largest
CHECKPOINT_WRITES = 256
WAL_FRAMES = 16384  # 64 MiB of 4 KiB pages
# The last commit a request made on the durable connection, which its answer awaits.
WROTE: ContextVar[list[int] | None] = ContextVar("wrote", default=None)
META = """CREATE TABLE IF NOT EXISTS meta (
    install_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL, runtime TEXT
) STRICT"""


MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "ALTER TABLE machines ADD COLUMN token_id TEXT",
        "ALTER TABLE snapshots ADD COLUMN token_id TEXT",
        "ALTER TABLE operations ADD COLUMN token_id TEXT",
        # Not an UPDATE: the new form of k can already be another caller's key.
        """CREATE TEMP TABLE moved AS
           SELECT 'owner/' || key AS key, fingerprint, status, response, created_at
           FROM idempotency""",
        "DELETE FROM idempotency",
        "INSERT INTO idempotency SELECT * FROM moved",
        "DROP TABLE moved",
    ),
    2: (
        # A rowid the purge frees can come back; an AUTOINCREMENT seq never does.
        """CREATE TABLE machines_new (
            seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL, state TEXT NOT NULL, desired_state TEXT NOT NULL,
            revision INTEGER NOT NULL, template_id TEXT NOT NULL,
            template_version TEXT NOT NULL, template_digest TEXT NOT NULL,
            vcpus INTEGER NOT NULL, mem_mib INTEGER NOT NULL, disk_gib INTEGER NOT NULL,
            priority TEXT NOT NULL, idle_action TEXT NOT NULL,
            idle_after_seconds INTEGER NOT NULL, max_run_minutes INTEGER NOT NULL,
            delete_at TEXT, egress_mode TEXT NOT NULL, egress_hosts TEXT NOT NULL,
            secrets TEXT NOT NULL, metadata TEXT NOT NULL, env TEXT NOT NULL,
            snapshot_id TEXT, instance_id TEXT, last_activity_at TEXT NOT NULL,
            auto_stopped_at TEXT, run_started_at TEXT, ready_at TEXT,
            last_error_code TEXT, last_error_message TEXT, last_error_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL, token_id TEXT
        ) STRICT""",
        "INSERT INTO machines_new SELECT rowid, * FROM machines",
        "DROP TABLE machines",
        "ALTER TABLE machines_new RENAME TO machines",
    ),
    3: ("ALTER TABLE machines ADD COLUMN start_on_boot INTEGER NOT NULL DEFAULT 0",),
    4: (
        # Schema 1 had no tokens table, and the schema makes it after the steps.
        """CREATE TABLE IF NOT EXISTS tokens (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, scope TEXT NOT NULL,
            machine_id TEXT, max_machines INTEGER NOT NULL,
            sha256 TEXT NOT NULL UNIQUE, created TEXT NOT NULL, expires TEXT,
            last_used TEXT, revoked TEXT
        ) STRICT""",
        "ALTER TABLE tokens ADD COLUMN made_by TEXT",
    ),
    5: ("ALTER TABLE meta ADD COLUMN runtime TEXT",),
    6: ("ALTER TABLE operations ADD COLUMN steps TEXT NOT NULL DEFAULT '[]'",),
    7: (
        "ALTER TABLE operations ADD COLUMN maker TEXT",
        """UPDATE operations SET maker = (
            SELECT token_id FROM machines WHERE machines.id = operations.machine_id)""",
    ),
    8: (),  # The schema makes the empty audit table, which no step reads.
    9: (),  # the schema adds batches and runs
}
MAKER = "(SELECT token_id FROM machines WHERE id = :machine_id)"


def migrate(
    path: Path,
    target: int = SCHEMA_VERSION,
    steps: Mapping[int, tuple[str, ...]] = MIGRATIONS,
    runtime: str | None = None,
) -> None:
    """Brings the schema up to `target`. An upgrade passes the runtime that the old
    hostboxd ran, which a database that names none records."""
    database = sqlite3.connect(path, isolation_level=None)
    try:
        database.execute("BEGIN IMMEDIATE")
        found = database.execute("SELECT schema_version FROM meta").fetchone()[0]
        for version in range(found, target):
            for statement in steps[version]:
                database.execute(statement)
        database.execute("UPDATE meta SET schema_version = ?", (max(found, target),))
        columns = {row[1] for row in database.execute("PRAGMA table_info(meta)")}
        if runtime and "runtime" in columns:
            sql = "UPDATE meta SET runtime = ? WHERE runtime IS NULL"
            database.execute(sql, (runtime,))
        database.execute("COMMIT")
    finally:
        database.close()


@dataclass
class Refused(Exception):
    code: HttpErrorCode
    operation_id: t.OperationId | None = None


class NewerSchema(Exception):
    pass


def _logged(job: Future) -> None:
    if not job.cancelled() and (error := job.exception()):
        logging.error("a write nothing waited for failed", exc_info=error)


def fingerprint(method: str, path: str, body: bytes) -> str:
    parts = (method.encode(), path.encode(), body)
    return hashlib.sha256(b"\0".join(parts)).hexdigest()


def _encode(value: object) -> object:
    if isinstance(value, datetime):
        # Fixed width, so that text order is time order.
        text = value.astimezone(UTC).isoformat(timespec="microseconds")
        return text.replace("+00:00", "Z")
    return json.dumps(value) if isinstance(value, tuple | Mapping) else value


def _decode(hint: Any, raw: Any) -> object:
    kind = get_args(hint)[0] if isinstance(hint, UnionType) else hint
    kind = get_origin(kind) or kind
    if raw is None:
        return None
    if kind is datetime:
        return datetime.fromisoformat(raw)
    if kind is bool:
        return bool(raw)
    if kind is tuple or kind is Mapping:
        return (tuple if kind is tuple else dict)(json.loads(raw))
    return kind(raw) if isinstance(kind, EnumType) else raw


hints_of = cache(get_type_hints)


def _load[T](record: type[T], row: sqlite3.Row) -> T:
    decoded = {k: _decode(hint, row[k]) for k, hint in hints_of(record).items()}
    return record(**decoded)


def _row(record: Any) -> dict[str, object]:
    return {f.name: _encode(getattr(record, f.name)) for f in fields(record)}


@dataclass(frozen=True, slots=True)
class Transaction:
    """Read or change rows within the lifetime of a store context manager."""

    _conn: sqlite3.Connection
    moved: set[str] = field(default_factory=set)  # operations, batches it wrote
    committed: list[bool] = field(default_factory=list)  # [True] once COMMIT returned

    def _one[T](self, record: type[T], sql: str, args: Any) -> T | None:
        row = self._conn.execute(sql, args).fetchone()
        return _load(record, row) if row else None

    def _insert(self, table: str, record: Any, **more: str) -> None:
        """`more` gives columns the record lacks, each from an SQL expression."""
        row = _row(record)
        names = ", ".join(f'"{name}"' for name in [*row, *more])
        values = ", ".join([*(f":{name}" for name in row), *more.values()])
        self._conn.execute(f"INSERT INTO {table} ({names}) VALUES ({values})", row)

    def _update[T](
        self, table: str, record: T, fixed: set[str], where: str, bump: str = ""
    ) -> T | None:
        """Sets only the columns whose values change: SQLite rewrites the index
        entries of every column an UPDATE names, and the WAL takes each page whole."""
        row = _row(record)
        sql = f"SELECT * FROM {table} WHERE id = :id"
        if not (now := self._conn.execute(sql, row).fetchone()):
            return None
        sets = [f'"{n}" = :{n}' for n in row if n not in fixed and now[n] != row[n]]
        if not (sets := ", ".join(sets + ([bump] if bump else []))):
            return self._one(type(record), f"SELECT * FROM {table} {where}", row)
        sql = f"UPDATE {table} SET {sets} {where} RETURNING *"
        return self._one(type(record), sql, row)

    def machine(self, id: t.MachineId) -> t.Machine | None:
        return self._one(t.Machine, "SELECT * FROM machines WHERE id = ?", (id,))

    def machines(self) -> list[t.Machine]:
        """Every row, tombstones included, oldest first."""
        rows = self._conn.execute("SELECT * FROM machines ORDER BY id")
        return [_load(t.Machine, r) for r in rows]

    def live_machines(self) -> list[t.Machine]:
        """Every row but tombstones, oldest first."""
        sql = """SELECT * FROM machines INDEXED BY machines_live_name
                 WHERE state <> 'deleted' ORDER BY id"""
        rows = self._conn.execute(sql)
        return [_load(t.Machine, r) for r in rows]

    def machines_at_work(self) -> list[t.Machine]:
        """Live rows, and the tombstones that hold a slot or an active operation."""
        sql = f"""SELECT * FROM machines INDEXED BY machines_live_name
                  WHERE state <> 'deleted'
                  UNION SELECT * FROM machines WHERE id IN (
                      SELECT machine_id FROM slots UNION
                      SELECT machine_id FROM operations WHERE {ACTIVE})
                  ORDER BY id"""
        return [_load(t.Machine, r) for r in self._conn.execute(sql)]

    def last_machine(self) -> int:
        """The highest seq. A new row takes one above every seq ever given."""
        sql = "SELECT coalesce(max(seq), 0) FROM machines"
        return self._conn.execute(sql).fetchone()[0]

    def tombstones(self, ids: Collection[str], made_by: int) -> list[t.Machine]:
        """The tombstones among ids whose rows were made by made_by."""
        sql = """SELECT m.* FROM json_each(?) AS j CROSS JOIN machines AS m
                 ON m.id = j.value WHERE m.state = 'deleted' AND m.seq <= ?"""
        rows = self._conn.execute(sql, (json.dumps(sorted(ids)), made_by))
        return [_load(t.Machine, r) for r in rows]

    def machine_by_ref(self, ref: str) -> t.Machine | None:
        sql = """SELECT * FROM machines WHERE id = ?1 OR name = ?1
                 ORDER BY state = 'deleted', id DESC LIMIT 1"""
        return self._one(t.Machine, sql, (ref,))

    def machine_page(
        self, state: t.MachineState | None, labels: list[tuple[str, str]],
        before: int | None, limit: int, mine: t.TokenId | None = None,
    ) -> list[t.Machine]:  # fmt: skip
        """Newest first, below the position before. A tombstone shows only when
        its state is asked for, so a page of live machines reads no tombstone."""
        index, which = ("machines_state", "state = ?1") if state else (
            "machines_live_name", "state <> 'deleted'"
        )  # fmt: skip
        sql = f"""SELECT * FROM machines INDEXED BY {index} WHERE {which}
                  AND (?2 IS NULL OR rowid < ?2) AND (?3 IS NULL OR token_id = ?3)"""
        label = "SELECT 1 FROM json_each(metadata) WHERE key = ? AND value = ?"
        sql += f" AND EXISTS ({label})" * len(labels)
        args = [state, before, mine, *(part for pair in labels for part in pair), limit]
        rows = self._conn.execute(f"{sql} ORDER BY rowid DESC LIMIT ?", args)
        return [_load(t.Machine, r) for r in rows]

    def position(self, table: Literal["machines", "operations"], id: str) -> int | None:
        """Where a row sorts in its listing, which a page's cursor names."""
        sql = f"SELECT rowid FROM {table} WHERE id = ?"
        found = self._conn.execute(sql, (id,)).fetchone()
        return found and found[0]

    def count_machines_of(self, token_id: t.TokenId) -> int:
        sql = "SELECT count(*) FROM machines WHERE token_id = ? AND state <> 'deleted'"
        return self._conn.execute(sql, (token_id,)).fetchone()[0]

    def insert_machine(self, machine: t.Machine) -> None:
        try:
            self._insert("machines", machine)
        except sqlite3.IntegrityError as error:
            taken = self.machine(machine.id) is None
            code = HttpErrorCode.NAME_TAKEN if taken else HttpErrorCode.INTERNAL
            raise Refused(code) from error

    def write_machine(self, machine: t.Machine) -> t.Machine | None:
        """None means a stale revision. instance_id moves only with the slot row,
        and token_id never, since each operation copies it as its maker."""
        fixed = {"id", "revision", "instance_id", "token_id"}
        where = "WHERE id = :id AND revision = :revision"
        try:
            return self._update(
                "machines", machine, fixed, where, bump="revision = revision + 1"
            )
        except sqlite3.IntegrityError as error:
            raise Refused(HttpErrorCode.NAME_TAKEN) from error

    def operation(self, id: t.OperationId) -> t.Operation | None:
        return self._one(t.Operation, "SELECT * FROM operations WHERE id = ?", (id,))

    def active_operations(self) -> list[t.Operation]:
        sql = f"SELECT * FROM operations WHERE {ACTIVE} ORDER BY enqueued_at, id"
        return [_load(t.Operation, r) for r in self._conn.execute(sql)]

    def active_operation(self, machine_id: t.MachineId) -> t.Operation | None:
        sql = f"SELECT * FROM operations WHERE machine_id = ? AND {ACTIVE}"
        return self._one(t.Operation, sql, (machine_id,))

    def last_run(self, machine_id: t.MachineId) -> t.Operation | None:
        """The latest operation that asked for an instance, however it ended."""
        sql = """SELECT * FROM operations WHERE machine_id = ?
                 AND type IN ('create', 'start', 'resume')
                 ORDER BY created_at DESC, id DESC LIMIT 1"""
        return self._one(t.Operation, sql, (machine_id,))

    def operation_page(
        self, machine_id: t.MachineId | None, state: t.OperationState | None,
        before: int | None, limit: int, mine: t.TokenId | None = None,
    ) -> list[t.Operation]:  # fmt: skip
        """Newest first, below the position before. A machine's page reads that
        machine's operations, a token's those of the machines it made, and a page of
        queued or running ones, of every machine, only the active rows."""
        of = "?1 IS NULL" if machine_id is None else "o.machine_id = ?1"
        # A machine's few rows beat walking every row its maker has.
        maker = "o.maker" if machine_id is None else "+o.maker"
        made = "?5 IS NULL" if mine is None else f"{maker} = ?5"
        below = "?3 IS NULL" if before is None else "o.rowid < ?3"  # a seek, not a walk
        source = "operations AS o"
        if machine_id is None and state in ("queued", "running"):
            # The index holds no ended row, so the history's length costs nothing.
            source += " INDEXED BY operations_one_active"
            below += f" AND {ACTIVE}"
        sql = f"""SELECT o.* FROM {source} WHERE {of} AND {made} AND {below}
                  AND (?2 IS NULL OR o.state = ?2)
                  ORDER BY o.rowid DESC LIMIT ?4"""
        rows = self._conn.execute(sql, (machine_id, state, before, limit, mine))
        return [_load(t.Operation, r) for r in rows]

    def insert_operation(self, operation: t.Operation) -> None:
        self.moved.add(operation.id)
        try:
            self._insert("operations", operation, maker=MAKER)
        except sqlite3.IntegrityError as error:
            if self.operation(operation.id):
                raise Refused(HttpErrorCode.INTERNAL) from error
            active = self.active_operation(operation.machine_id)
            raise Refused(HttpErrorCode.OPERATION_CONFLICT, active.id) from error

    def write_operation(self, operation: t.Operation) -> t.Operation | None:
        """None means the operation had already ended and nothing changed."""
        self.moved.add(operation.id)
        where = f"WHERE id = :id AND {ACTIVE}"
        return self._update("operations", operation, {"id", "steps"}, where)

    def add_steps(self, id: t.OperationId, calls: list[list[dict]]) -> None:
        """Only this writes `steps`, so a stale copy of the row never undoes it."""
        sql = "SELECT steps FROM operations WHERE id = ?"
        if not calls or not (row := self._conn.execute(sql, (id,)).fetchone()):
            return
        had = [s for s in json.loads(row[0]) if "call" in s]
        last = max((s["call"] for s in had), default=0)
        new = [s | {"call": last + n} for n, call in enumerate(calls, 1) for s in call]
        total, kept = last + len(calls), STEPS_KEPT
        steps = [s for s in had + new if s["call"] <= kept]
        if total > 2 * kept:
            steps.append({"step": "left_out", "calls": total - 2 * kept})
        steps += [s for s in had + new if s["call"] > max(total - kept, kept)]
        sql = "UPDATE operations SET steps = ? WHERE id = ?"
        self._conn.execute(sql, (json.dumps(steps), id))

    def submit(
        self, read: t.Machine, row: t.Machine, operation: t.Operation, *,
        replaces: bool = False,
    ) -> bool:  # fmt: skip
        """The one way intent changes. False means read is stale and nothing did."""
        if not self.write_machine(replace(row, revision=read.revision)):
            return False
        active = self.active_operation(read.id)
        if active and (replaces or overrides(operation.type, active.type)):
            ended = supersede(active, operation.type, operation.created_at)
            self.write_operation(ended)
            self.settle_snapshot(read.id, None)
        self.insert_operation(operation)
        if operation.type in ENDS_LEASES:
            self._conn.execute("DELETE FROM leases WHERE machine_id = ?", (read.id,))
        return True

    def repair(self, read: t.Machine, row: t.Machine) -> bool:
        """The reconciler's commit. False means read is stale and nothing changed."""
        if not self.write_machine(replace(row, revision=read.revision)):
            return False
        self.release_slot(read.id, row.updated_at)
        self._conn.execute("DELETE FROM leases WHERE machine_id = ?", (read.id,))
        return True

    def snapshots(self) -> list[t.Snapshot]:
        rows = self._conn.execute("SELECT * FROM snapshots ORDER BY id")
        return [_load(t.Snapshot, r) for r in rows]

    def snapshot_by_ref(self, ref: str) -> t.Snapshot | None:
        sql = "SELECT * FROM snapshots WHERE id = ?1 OR name = ?1"
        return self._one(t.Snapshot, sql, (ref,))

    def insert_snapshot(self, snapshot: t.Snapshot) -> None:
        try:
            self._insert("snapshots", snapshot)
        except sqlite3.IntegrityError as error:
            raise Refused(HttpErrorCode.NAME_TAKEN) from error

    def copying_from(self, id: t.SnapshotId) -> t.Operation | None:
        """The create of a machine whose disk may not be copied from it yet."""
        sql = """SELECT o.* FROM operations o JOIN machines m ON m.id = o.machine_id
                 WHERE m.snapshot_id = ? AND m.state = 'creating'
                 AND o.state IN ('queued', 'running') LIMIT 1"""
        return self._one(t.Operation, sql, (id,))

    def waiting_on(self, machine_id: t.MachineId) -> list[t.MachineId]:
        """The machines still being made from a snapshot of this one."""
        sql = """SELECT m.id FROM machines m JOIN snapshots s ON s.id = m.snapshot_id
                 WHERE s.machine_id = ? AND m.state = 'creating'"""
        return [row[0] for row in self._conn.execute(sql, (machine_id,))]

    def retire_snapshot(self, id: t.SnapshotId) -> None:
        sql = "UPDATE snapshots SET state = ? WHERE id = ?"
        self._conn.execute(sql, (t.SnapshotState.DELETING, id))

    def settle_snapshot(self, machine_id: t.MachineId, size: int | None) -> None:
        """Ends a machine's saving row. With no size, the row goes to be swept."""
        sql = """UPDATE snapshots SET state = ?, size_bytes = coalesce(?, size_bytes)
                 WHERE machine_id = ? AND state = 'saving'"""
        state = t.SnapshotState.DELETING if size is None else t.SnapshotState.READY
        self._conn.execute(sql, (state, size, machine_id))

    def drop_snapshot(self, id: t.SnapshotId) -> None:
        self._conn.execute("DELETE FROM snapshots WHERE id = ?", (id,))

    def insert_token(self, token: t.Token) -> None:
        self._insert("tokens", token)

    def token_by_hash(self, sha256: str) -> t.Token | None:
        return self._one(t.Token, "SELECT * FROM tokens WHERE sha256 = ?", (sha256,))

    def token_by_ref(self, ref: str) -> t.Token | None:
        """A name names the newest token that had it."""
        sql = """SELECT * FROM tokens WHERE id = ?1 OR name = ?1
                 ORDER BY id = ?1 DESC, rowid DESC LIMIT 1"""
        return self._one(t.Token, sql, (ref,))

    def tokens_named(self, ref: str) -> list[t.Token]:
        sql = "SELECT * FROM tokens WHERE id = ?1 OR name = ?1 ORDER BY rowid"
        return [_load(t.Token, row) for row in self._conn.execute(sql, (ref,))]

    def tokens(self, revoked_since: datetime) -> list[t.Token]:
        sql = "SELECT * FROM tokens WHERE revoked IS NULL OR revoked > ? ORDER BY rowid"
        rows = self._conn.execute(sql, (_encode(revoked_since),))
        return [_load(t.Token, row) for row in rows]

    def token_live(self, id: t.TokenId, at: datetime) -> bool:
        sql = """SELECT 1 FROM tokens WHERE id = ?1 AND revoked IS NULL
                 AND (expires IS NULL OR expires > ?2)"""
        return self._conn.execute(sql, (id, _encode(at))).fetchone() is not None

    def reissue_token(self, id: t.TokenId, sha256: str, expires: datetime) -> None:
        """A new value and end for a live token, as an OAuth refresh makes."""
        sql = """UPDATE tokens SET sha256 = ?, expires = ?
                 WHERE id = ? AND revoked IS NULL"""
        self._conn.execute(sql, (sha256, _encode(expires), id))

    def revoke_token(self, id: t.TokenId, at: datetime) -> None:
        sql = "UPDATE tokens SET revoked = coalesce(revoked, ?) WHERE id = ?"
        self._conn.execute(sql, (_encode(at), id))

    def secret(self, name: str) -> t.Secret | None:
        return self._one(t.Secret, "SELECT * FROM secrets WHERE name = ?", (name,))

    def secrets(self) -> list[t.Secret]:
        rows = self._conn.execute("SELECT * FROM secrets ORDER BY name")
        return [_load(t.Secret, row) for row in rows]

    def put_secret(self, secret: t.Secret) -> None:
        self._conn.execute("DELETE FROM secrets WHERE name = ?", (secret.name,))
        self._insert("secrets", secret)

    def delete_secret(self, name: str) -> bool:
        sql = "DELETE FROM secrets WHERE name = ?"
        return self._conn.execute(sql, (name,)).rowcount > 0

    def token_used(self, id: t.TokenId, at: datetime) -> None:
        sql = """UPDATE tokens SET last_used = ?1
                 WHERE id = ?2 AND (last_used IS NULL OR last_used <= ?3)"""
        self._conn.execute(sql, (_encode(at), id, _encode(at - timedelta(minutes=1))))

    def wanting(self, overhead_mib: int, limit: int, *, joined: bool) -> list[Waiting]:
        """In queue order. Those not joined are on their way, making a disk."""
        sql = f"""SELECT o.*, m.vcpus AS vcpus, m.mem_mib + ? AS mem_mib
                  FROM {WANTS_A_SLOT} {JOINED if joined else ""}
                  ORDER BY {QUEUE_ORDER} LIMIT ?"""
        return [
            Waiting(
                operation=_load(t.Operation, row), vcpus=row["vcpus"],
                mem_mib=row["mem_mib"],
            )
            for row in self._conn.execute(sql, (overhead_mib, limit))
        ]  # fmt: skip

    def count_wanting(self) -> int:
        sql = f"SELECT count(*) FROM {WANTS_A_SLOT}"
        return self._conn.execute(sql).fetchone()[0]

    def queue_position(self, id: t.OperationId) -> int | None:
        queue = f"{WANTS_A_SLOT} {JOINED}"
        sql = f"""SELECT count(*) FROM {queue} AND ({QUEUE_ORDER}) <=
                  (SELECT {QUEUE_ORDER} FROM {queue} AND o.id = ?)"""
        return self._conn.execute(sql, (id,)).fetchone()[0] or None

    def slots(self) -> list[t.Slot]:
        return [_load(t.Slot, r) for r in self._conn.execute("SELECT * FROM slots")]

    def _set_instance(self, machine_id: str, instance_id: str | None, at: datetime):
        sql = """UPDATE machines
                 SET instance_id = ?, revision = revision + 1, updated_at = ?
                 WHERE id = ?"""
        self._conn.execute(sql, (instance_id, _encode(at), machine_id))

    def acquire_slot(self, slot: t.Slot, budget: t.Budget) -> t.Slot | None:
        """The slot the machine now holds, or None if this one does not fit."""
        sql = "SELECT * FROM slots WHERE machine_id = ?"
        if held := self._one(t.Slot, sql, (slot.machine_id,)):
            return held
        sql = """INSERT INTO slots
                 SELECT :machine_id, :instance_id, :vcpus, :mem_mib, :acquired_at
                 FROM (SELECT count(*) AS held, coalesce(sum(mem_mib), 0) AS mem,
                              coalesce(sum(vcpus), 0) AS cpus FROM slots)
                 WHERE held < :max_instances AND mem + :mem_mib <= :mem_budget_mib
                   AND cpus + :vcpus <= :vcpu_budget"""
        if not self._conn.execute(sql, _row(slot) | asdict(budget)).rowcount:
            return None
        self._set_instance(slot.machine_id, slot.instance_id, slot.acquired_at)
        return slot

    def release_slot(self, machine_id: t.MachineId, at: datetime) -> None:
        sql = "DELETE FROM slots WHERE machine_id = ?"
        if self._conn.execute(sql, (machine_id,)).rowcount:
            self._set_instance(machine_id, None, at)

    def hold_lease(self, lease: t.Lease, now: datetime, most: int) -> bool:
        """False means the machine has its most leases and this is not one of them."""
        sql = "DELETE FROM leases WHERE machine_id = ? AND expires_at <= ?"
        self._conn.execute(sql, (lease.machine_id, _encode(now)))
        sql = """INSERT INTO leases SELECT :machine_id, :lease_id, :expires_at
                 WHERE :most > (SELECT count(*) FROM leases
                                WHERE machine_id = :machine_id)
                    OR EXISTS (SELECT 1 FROM leases WHERE machine_id = :machine_id
                               AND lease_id = :lease_id)
                 ON CONFLICT DO UPDATE SET expires_at = excluded.expires_at"""
        return bool(self._conn.execute(sql, _row(lease) | {"most": most}).rowcount)

    def release_lease(self, machine_id: t.MachineId, lease_id: str) -> bool:
        sql = "DELETE FROM leases WHERE machine_id = ? AND lease_id = ?"
        return bool(self._conn.execute(sql, (machine_id, lease_id)).rowcount)

    def lease_ends(self) -> dict[t.MachineId, datetime]:
        """When the last lease of each machine ends, expired ones included."""
        sql = "SELECT machine_id, max(expires_at) FROM leases GROUP BY machine_id"
        rows = self._conn.execute(sql)
        return {id: datetime.fromisoformat(end) for id, end in rows}

    def replay(self, key: str, fingerprint: str) -> t.Idempotency | None:
        """The first response for this key, or None if the key is new."""
        sql = "SELECT * FROM idempotency WHERE key = ?"
        first = self._one(t.Idempotency, sql, (key,))
        if first and first.fingerprint != fingerprint:
            raise Refused(HttpErrorCode.IDEMPOTENCY_CONFLICT)
        return first

    def remember(self, row: t.Idempotency) -> None:
        self._insert("idempotency", row)

    def purge_idempotency(self, now: datetime) -> None:
        sql = "DELETE FROM idempotency WHERE created_at < ?"
        self._conn.execute(sql, (_encode(now - KEPT_FOR),))

    def purge_tombstones(self, now: datetime) -> None:
        """The rows of machines long deleted. Their events go by their own rule."""
        old = """FROM machines INDEXED BY machines_deleted_at
                 WHERE state = 'deleted' AND updated_at < ?"""
        cutoff = (_encode(now - KEPT_FOR),)
        for table in ("operations", "leases", "execs"):
            sql = f"DELETE FROM {table} WHERE machine_id IN (SELECT id {old})"
            self._conn.execute(sql, cutoff)
        self._conn.execute(f"DELETE {old}", cutoff)

    def touch(self, machine_id: t.MachineId, at: datetime) -> None:
        sql = """UPDATE machines SET last_activity_at = ?, revision = revision + 1
                 WHERE id = ?"""
        self._conn.execute(sql, (_encode(at), machine_id))

    def begin_exec(self, row: t.Exec) -> None:
        self._insert("execs", row)
        self.touch(row.machine_id, row.started_at)
        sql = """DELETE FROM execs
                 WHERE machine_id = ?1 AND exit_code IS NOT NULL AND id NOT IN
                 (SELECT id FROM execs WHERE machine_id = ?1
                  ORDER BY id DESC LIMIT ?2)"""
        self._conn.execute(sql, (row.machine_id, EXECS_KEPT))

    def end_exec(self, row: t.Exec, at: datetime) -> None:
        fixed = {"id", "machine_id", "command", "started_at"}
        self._update("execs", row, fixed, "WHERE id = :id")
        self.touch(row.machine_id, at)

    def open_execs(self) -> list[t.Exec]:
        sql = "SELECT * FROM execs WHERE exit_code IS NULL"
        return [_load(t.Exec, r) for r in self._conn.execute(sql)]

    def execs(self, machine_id: t.MachineId, limit: int = -1) -> list[t.Exec]:
        """Newest first. A limit under 0 is none, as SQLite has it."""
        sql = "SELECT * FROM execs WHERE machine_id = ? ORDER BY id DESC LIMIT ?"
        rows = self._conn.execute(sql, (machine_id, limit))
        return [_load(t.Exec, r) for r in rows]

    def keep_audit(self, rows: list[t.Audit], now: datetime) -> int:
        """Writes entries of the trail, and removes the oldest rows past its bounds,
        looking only at the oldest AUDIT_BATCH, as trim_events does."""
        for row in rows:
            self._insert("audit", row)
        sql = """DELETE FROM audit WHERE seq IN (
                     SELECT seq FROM (SELECT seq, at FROM audit ORDER BY seq LIMIT ?3)
                     WHERE at < ?1 OR seq <= (SELECT max(seq) FROM audit) - ?2)"""
        cut = (_encode(now - AUDIT_FOR), AUDIT_KEPT, AUDIT_BATCH)
        return self._conn.execute(sql, cut).rowcount

    def audit_seq(self) -> int:
        """The last seq the trail gave, which AUTOINCREMENT keeps after its row goes."""
        sql = "SELECT seq FROM sqlite_sequence WHERE name = 'audit'"
        return (self._conn.execute(sql).fetchone() or (0,))[0]

    def audit_page(
        self, token: str | None, since: datetime | None, until: datetime | None,
        before: int | None, limit: int, agents_only: bool,
    ) -> list[t.Audit]:  # fmt: skip
        args = {"token": token, "since": since and _encode(since),
                "until": until and _encode(until), "before": before}  # fmt: skip
        found = {"token": "(token_id = :token OR token_name = :token)",
                 "since": "at >= :since", "until": "at < :until",
                 "before": "seq < :before"}  # fmt: skip
        where = [found[k] for k, v in args.items() if v is not None]
        where += ["scope <> 'owner'"] if agents_only else []
        sql = f"SELECT * FROM audit WHERE {' AND '.join(where) or '1'} ORDER BY seq"
        rows = self._conn.execute(f"{sql} DESC LIMIT :limit", args | {"limit": limit})
        return [_load(t.Audit, r) for r in rows]

    def append_event(
        self,
        at: datetime,
        kind: str,
        data: Mapping[str, object],
        machine_id: t.MachineId | None = None,
        operation_id: t.OperationId | None = None,
    ) -> t.Event:
        sql = """INSERT INTO events (at, kind, machine_id, operation_id, data)
                 VALUES (?, ?, ?, ?, ?) RETURNING *"""
        args = (_encode(at), kind, machine_id, operation_id, _encode(data))
        return self._one(t.Event, sql, args)

    def events_after(self, seq: int, limit: int) -> list[t.Event]:
        sql = "SELECT * FROM events WHERE seq > ? ORDER BY seq LIMIT ?"
        return [_load(t.Event, r) for r in self._conn.execute(sql, (seq, limit))]

    def trim_events(self, now: datetime) -> int:
        """Removes what retention lets go from the front of the oldest EVENTS_BATCH
        rows, and stops at the first row it keeps, so what is left has no gap."""
        week, day = _encode(now - KEPT_FOR), _encode(now - EVENTS_FLOOR)
        newest, cut = self.last_event(), 0
        oldest = "SELECT seq, at FROM events ORDER BY seq LIMIT ?"
        for seq, at in self._conn.execute(oldest, (EVENTS_BATCH,)).fetchall():
            if seq == newest or not (
                at < week or at < day and seq <= newest - EVENTS_KEPT
            ):
                break
            cut = seq
        gone = "DELETE FROM events WHERE seq <= ?"
        return self._conn.execute(gone, (cut,)).rowcount if cut else 0

    def trim_operations(self, now: datetime, after: int) -> tuple[int, int]:
        """Removes what retention lets go among the OPERATIONS_BATCH rows after
        rowid `after`. Returns how many went, and the rowid to go on after, or 0
        once the pass reached the end."""
        sql = """SELECT count(*), coalesce(max(rowid), 0) FROM (SELECT rowid
                 FROM operations WHERE rowid > ? ORDER BY rowid LIMIT ?)"""
        seen, last = self._conn.execute(sql, (after, OPERATIONS_BATCH)).fetchone()
        sql = f"""DELETE FROM operations WHERE rowid > ?1 AND rowid <= ?2
            AND NOT {ACTIVE} AND updated_at < ?3
            AND created_at < (SELECT n.created_at FROM operations n
                WHERE n.machine_id = operations.machine_id
                ORDER BY n.created_at DESC LIMIT 1 OFFSET ?4)
            AND id IS NOT (SELECT r.id FROM operations r
                WHERE r.machine_id = operations.machine_id
                AND r.type IN ('create', 'start', 'resume')
                ORDER BY r.created_at DESC, r.id DESC LIMIT 1)"""
        week = _encode(now - KEPT_FOR)
        args = (after, last, week, OPERATIONS_KEPT - 1)
        gone = self._conn.execute(sql, args).rowcount if seen else 0
        return gone, last if seen == OPERATIONS_BATCH else 0

    def trim_tokens(self, now: datetime) -> int:
        """Removes up to TOKENS_BATCH tokens that ended more than KEPT_FOR ago and
        that nothing kept names. The names are read before any row goes, so a
        maker goes a commit after the last token it made."""
        sql = f"""DELETE FROM tokens WHERE rowid IN (SELECT rowid FROM tokens x
            WHERE min(coalesce(revoked, expires), coalesce(expires, revoked)) < ?1
            AND NOT EXISTS (SELECT 1 FROM tokens made WHERE made.made_by = x.id)
            AND id NOT IN (
                SELECT token_id FROM machines
                WHERE state <> 'deleted' AND token_id IS NOT NULL
                UNION SELECT token_id FROM snapshots WHERE token_id IS NOT NULL
                UNION SELECT token_id FROM operations
                WHERE {ACTIVE} AND token_id IS NOT NULL)
            ORDER BY rowid LIMIT ?2)"""
        args = (_encode(now - KEPT_FOR), TOKENS_BATCH)
        return self._conn.execute(sql, args).rowcount

    def first_event(self) -> int:
        sql = "SELECT coalesce(min(seq), 1) FROM events"
        return self._conn.execute(sql).fetchone()[0]

    def last_event(self) -> int:
        sql = "SELECT coalesce(max(seq), 0) FROM events"
        return self._conn.execute(sql).fetchone()[0]

    def count_events(self, kind: str, since: datetime) -> int:
        sql = "SELECT count(*) FROM events WHERE kind = ? AND at >= ?"
        return self._conn.execute(sql, (kind, _encode(since))).fetchone()[0]


def _weight(entry: t.Audit) -> int:
    """What an entry's text takes in memory. A string holds every character at the
    width of its widest, so a 4096-byte command with one emoji takes 16 KiB."""
    texts = entry.token_name, entry.call, entry.machine_id, entry.code, entry.command
    return sum(sys.getsizeof(text) for text in texts if text)


@dataclass(slots=True)
class _Batch:
    """Entries of the trail one commit writes. Whether it committed is read from its
    transaction, set as soon as COMMIT returns, so a failure after it never has the
    entries written twice."""

    rows: list[t.Audit]
    tx: Transaction | None = None
    gone: int = 0

    def __call__(self, tx: Transaction) -> int:
        self.tx, self.gone = tx, tx.keep_audit(self.rows, datetime.now(UTC))
        return self.gone

    @property
    def committed(self) -> bool:
        return self.tx is not None and bool(self.tx.committed)


class Store:
    """Own the SQLite connections and serialize writes for one host.

    Use read() for a short snapshot and await write() for a state change.
    A commit makes the change visible. flush() makes it durable.
    """

    def __init__(self, path: Path):
        self._lock = RLock()
        self._conn = sqlite3.connect(
            path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        with path.with_name(f"{path.name}.open-lock").open("w") as lock:
            # Switching a new file to WAL ignores the busy timeout.
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute(META)
            sql = """INSERT INTO meta (install_id, schema_version)
                     SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM meta)"""
            self._conn.execute(sql, (str(uuid4()), SCHEMA_VERSION))
            sql = "SELECT schema_version FROM meta"
            (found,) = self._conn.execute(sql).fetchone()
            if found > SCHEMA_VERSION:
                self._conn.close()
                raise NewerSchema(f"{path} has schema {found}")
            if found < SCHEMA_VERSION:
                migrate(path)
            sql = "SELECT install_id, schema_version, runtime FROM meta"
            self.meta = _load(t.Meta, self._conn.execute(sql).fetchone())
            self._conn.executescript(SCHEMA.read_text())
        self._records = sqlite3.connect(
            path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._records.row_factory = sqlite3.Row
        self._reader = sqlite3.connect(
            path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._reader.row_factory = sqlite3.Row
        self._reader.execute("PRAGMA query_only = ON")
        self._reading = Lock()
        self._checkpointer = sqlite3.connect(path, check_same_thread=False)
        for conn in (self._conn, self._records):
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA wal_autocheckpoint = 0")
        self._wal = path.with_name(f"{path.name}-wal")
        for read in (path, self._wal):  # Reads on the event loop.
            durable.no_atime_held(read)
        self._writes = self._written = self._synced = 0
        self._sync_lock = Lock()
        self._syncer = ThreadPoolExecutor(1, thread_name_prefix="hostbox-sync")
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="hostbox-write")
        self._watched: dict[str, set[asyncio.Future[None]]] = {}
        self._noted: deque[t.Audit] = deque()
        self._writing = _Batch([])  # the batch in flight, held until it commits
        self._keeping: asyncio.Task[int] | None = None
        self._stalled = False
        self.lost = self._unsaid = 0  # entries dropped unwritten, and since last said
        self._count = self._asked = 0  # entries noted, and noted when all were asked
        self._bytes = 0  # the text of the entries held, noted and writing
        sql = "SELECT seq FROM sqlite_sequence WHERE name = 'audit'"
        self._seq = (self._conn.execute(sql).fetchone() or (0,))[0]  # the last given

    def note(self, entry: t.Audit) -> None:
        """An entry of the trail, held until a batch writes it: no request makes a
        commit for it. Past AUDIT_HELD entries or AUDIT_HELD_BYTES of their text, the
        oldest is dropped, and counted, leaving a gap in seq. Each entry has its seq
        from here, so one shown while held keeps it when written. On the event loop."""
        self._seq += 1
        entry = replace(entry, seq=self._seq)
        self._noted.append(entry)
        self._bytes += _weight(entry)
        self._count += 1
        self._bound()
        if len(self._noted) >= AUDIT_BATCH and not self._stalled:
            self._keep()

    def _bound(self) -> None:
        while self._noted and (
            len(self._noted) + len(self._writing.rows) > AUDIT_HELD
            or self._bytes > AUDIT_HELD_BYTES
        ):
            self._bytes -= _weight(self._noted.popleft())
            self.lost, self._unsaid = self.lost + 1, self._unsaid + 1

    def _keep(self) -> asyncio.Task[int]:
        if self._keeping is None or self._keeping.done():
            self._keeping = asyncio.get_running_loop().create_task(self._kept())
        return self._keeping

    async def keep_noted(self) -> int:
        """Writes every entry held, and trims the trail: the rows it removed."""
        self._asked = self._count
        return await asyncio.shield(self._keep())

    def held(self, tx: Transaction) -> Iterator[t.Audit]:
        """The entries held unwritten, newest first, each with the seq it was given
        when noted. A batch whose commit tx sees is held no longer. On the loop."""
        last, writing = tx.audit_seq(), self._writing
        rows = [row for row in [*writing.rows, *self._noted] if (row.seq or 0) > last]
        yield from reversed(rows)

    async def _kept(self) -> int:
        """Queue one audit batch at a time so other writes can interleave.

        Retry an uncommitted batch first on the next tick. If the commit succeeded
        but a later callback failed, retrying would duplicate those entries.
        """
        gone = 0
        while True:
            take = min(AUDIT_BATCH, len(self._noted))
            batch = self._writing = _Batch([self._noted.popleft() for _ in range(take)])
            try:
                await asyncio.wrap_future(self.submit(batch, records=True))
            except Exception:
                if not batch.committed:
                    self._noted.extendleft(reversed(batch.rows))
                    self._writing, self._stalled = _Batch([]), True
                    self._bound()
                    logging.exception(HELD, len(self._noted))
                    return gone
                logging.exception(AFTER_COMMIT)
            gone += batch.gone
            self._writing, self._stalled = _Batch([]), False
            self._bytes -= sum(map(_weight, batch.rows))
            if self._unsaid:
                lost, self._unsaid = self._unsaid, 0
                logging.warning("%d entries of the audit trail were lost", lost)
            arrivals_since_request = self._count - self._asked
            requested_entries_left = len(self._noted) > arrivals_since_request
            if not requested_entries_left and len(self._noted) < AUDIT_BATCH:
                return gone

    @contextmanager
    def _atomically(self, conn: sqlite3.Connection) -> Iterator[Transaction]:
        with self._lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                wrote = conn.total_changes
                yield (tx := Transaction(conn))
                conn.commit()
                tx.committed.append(True)
            except BaseException:
                conn.rollback()
                raise
            if conn.total_changes > wrote:
                self._wrote(conn is self._conn)

    @contextmanager
    def unpromised(self) -> Iterator[None]:
        """Bookkeeping no answer reports, as when a token was last used: its
        commit is left to the next sync, and its request does not wait for one."""
        reset = WROTE.set(None)
        try:
            yield
        finally:
            WROTE.reset(reset)

    def _wrote(self, promised: bool) -> None:
        self._writes += 1
        if promised:
            self._written += 1
            if (mark := WROTE.get()) is not None:
                mark[0] = self._written
        if self._writes % CHECKPOINT_WRITES == 0:
            self._syncer.submit(self._checkpoint)

    async def flush(self, upto: int | None = None) -> None:
        """Returns once the commits up to `upto`, or all so far, are on the disk.
        The sync runs on one thread of its own, so the event loop never waits."""
        upto = self._written if upto is None else upto
        if self._synced < upto:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(self._syncer, self._sync, upto)

    def _sync(self, upto: int) -> None:
        with self._sync_lock:
            if self._synced >= upto:
                return
            # Read first: every commit counted here has written its frames.
            written = self._written
            self._fsync_wal()
            self._synced = written

    def _fsync_wal(self) -> None:
        """The WAL is appended in commit order and read back up to its first torn
        frame, so one sync keeps every commit before it and a loss keeps a prefix."""
        try:
            fd = os.open(self._wal, os.O_RDONLY)
        except FileNotFoundError:
            return  # SQLite removes it only after a checkpoint that synced it.
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _checkpoint(self) -> None:
        """PASSIVE waits for no reader or writer, so it holds up no commit. The next
        commit that finds the WAL wholly backfilled restarts it, and syncs its header
        on the loop. A commit made while this ran keeps the WAL from being so; once
        the WAL holds WAL_FRAMES since it last restarted, the rest is backfilled
        under the lock, so the next commit restarts it."""
        with self._sync_lock:
            sql = "PRAGMA wal_checkpoint(PASSIVE)"
            _, log, _ = self._checkpointer.execute(sql).fetchone()
            if log > WAL_FRAMES:
                with self._lock:
                    self._checkpointer.execute(sql)

    def reported(self) -> None:
        """The answer reports what earlier commits made, so it waits for them all."""
        if (mark := WROTE.get()) is not None:
            mark[0] = self._written

    def record_runtime(self, kind: str) -> None:
        with self.transaction():
            self._conn.execute("UPDATE meta SET runtime = ?", (kind,))
        self._sync(self._written)
        self.meta = replace(self.meta, runtime=kind)

    def transaction(self) -> AbstractContextManager[Transaction]:
        """Takes the write lock first, so reads inside cannot go stale. Never await.
        A commit is on the disk only after a flush; an answer that reports one waits
        for it. hostboxd opens one only on the writer thread and before it serves,
        since a held write would stall the event loop: there, read() and write()."""
        return self._atomically(self._conn)

    def records(self) -> AbstractContextManager[Transaction]:
        """A transaction for exec records. A power loss may lose its last commits."""
        return self._atomically(self._records)

    def submit[T](
        self, step: Callable[[Transaction], T],
        then: Callable[[T], None] | None = None, *, records: bool = False,
    ) -> Future[T]:  # fmt: skip
        """Runs step in one transaction on the store's one writer thread, so neither
        the commit nor SQLite's writes hold up the event loop. Steps commit in the
        order they were asked for, whether or not anyone still waits. Once one
        commits, then(result) runs on the event loop before its asker resumes; a step
        that fails runs nothing. A step never touches the event loop."""
        loop = asyncio.get_running_loop()
        run = partial(self._step, step, then, loop, records)
        return self._writer.submit(copy_context().run, run)

    async def write[T](
        self, step: Callable[[Transaction], T],
        then: Callable[[T], None] | None = None, *, records: bool = False,
    ) -> T:  # fmt: skip
        """Wait for a queued write. Cancelling the caller leaves the write queued."""
        job = self.submit(step, then, records=records)
        return await asyncio.shield(asyncio.wrap_future(job))

    def later(self, step: Callable[[Transaction], object], **kwargs: Any) -> None:
        """A write nothing waits for. A failure is logged; close() waits for it."""
        self.submit(step, **kwargs).add_done_callback(_logged)

    def _step[T](self, step, then, loop, records: bool) -> T:
        with self._atomically(self._records if records else self._conn) as tx:
            result = step(tx)
        with suppress(RuntimeError):  # A closed loop: recover() kicks at start.
            loop.call_soon_threadsafe(self._landed, then, result, tx.moved)
        return result

    def _landed(self, then, result, moved: set[str]) -> None:
        try:
            if then is not None:
                then(result)
        finally:
            for id in moved & self._watched.keys():
                for waiter in self._watched.pop(id):
                    if not waiter.done():
                        waiter.set_result(None)

    async def moves(self, operation_id: str, seconds: float) -> bool:
        """Whether a write on the writer thread committed a change to the operation
        within seconds. It returns as soon as one does."""
        with self.watching(operation_id) as waiter:
            await asyncio.wait([waiter], timeout=seconds)
            return waiter.done()

    @contextmanager
    def watching(self, id: str) -> Iterator[asyncio.Future[None]]:
        """A future done once a write commits a change to the operation or batch."""
        waiter = asyncio.get_running_loop().create_future()
        self._watched.setdefault(id, set()).add(waiter)
        try:
            yield waiter
        finally:
            if (left := self._watched.get(id)) is not None:
                left.discard(waiter)
                if not left:
                    del self._watched[id]

    @contextmanager
    def read(self) -> Iterator[Transaction]:
        """A transaction that only reads, on a connection of its own. It sees every
        commit that ended before it began, and waits for no writer, so the event
        loop may open one. A write in it fails."""
        with self._reading:
            self._reader.execute("BEGIN")
            try:
                yield Transaction(self._reader)
            finally:
                self._reader.rollback()


    def close(self) -> None:
        self._writer.shutdown()
        writing = self._writing  # it may have committed with the loop not run to say so
        rows = [*([] if writing.committed else writing.rows), *self._noted]
        for start in range(0, len(rows), AUDIT_BATCH):
            batch = _Batch(rows[start : start + AUDIT_BATCH])
            try:
                with self.records() as tx:
                    batch(tx)
            except Exception:
                if not batch.committed:
                    raise
                logging.exception(AFTER_COMMIT)
        self._syncer.submit(self._sync, self._written).result()
        self._syncer.shutdown()
        self._checkpointer.close()
        self._reader.close()
        self._records.close()
        self._conn.close()
