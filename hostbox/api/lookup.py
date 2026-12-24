"""Resolve machine and snapshot references within the caller's scope."""

import secrets
from collections.abc import Collection
from contextvars import ContextVar
from time import time_ns

from hostbox.api.auth import sees
from hostbox.api.errors import ApiError
from hostbox.domain import types as t
from hostbox.domain.errors import HttpErrorCode as Http

# The machine a request found or made, for its entry in the trail.
FOUND: ContextVar[dict | None] = ContextVar("FOUND", default=None)
# The batch and index of the run whose drive sends this call, never a client's.
RUN: ContextVar[tuple[str, int] | None] = ContextVar("RUN", default=None)
CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"


def ulid() -> str:
    bits = time_ns() // 10**6 << 80 | secrets.randbits(80)
    return "".join(CROCKFORD[bits >> shift & 31] for shift in range(125, -1, -5))


def find(tx, ref: str) -> t.Machine:
    machine = tx.machine_by_ref(ref)
    if machine and sees(machine):
        if (found := FOUND.get()) is not None:
            found["machine"] = machine.id
        return machine
    raise ApiError(Http.NOT_FOUND, f"no machine {ref}")


def shown(snapshot: t.Snapshot, stuck: Collection[str] = ()) -> bool:
    """A fork's snapshot, named by its id, is gone once the last create from it
    ends: that commit retires it, and its removal runs after. One whose removal
    failed is `stuck`, holds disk, and is shown again so it can be asked for."""
    retired = snapshot.state is t.SnapshotState.DELETING
    hidden = retired and snapshot.name == snapshot.id and snapshot.id not in stuck
    return sees(snapshot) and not hidden


def find_snapshot(tx, ref: str, stuck: Collection[str] = ()) -> t.Snapshot:
    snapshot = tx.snapshot_by_ref(ref)
    if snapshot and shown(snapshot, stuck):
        return snapshot
    raise ApiError(Http.NOT_FOUND, f"no snapshot {ref}")
