"""Finish tracking commands that outlived their daemon."""

import asyncio
import logging
from dataclasses import replace
from datetime import UTC, datetime

from hostbox.domain import types as t
from hostbox.runtime.base import ExecSpec, Runtime, RuntimeUnavailable, kill_by_token
from hostbox.store.store import Store

KILL_SECONDS = 30
KILL_RETRY_SECONDS = 5
KILLED_EXIT_CODE = 137


async def kill_orphan(store: Store, runtime: Runtime, row: t.Exec) -> bool:
    """False leaves the record open: the command is saved, and a resume brings it back.

    Images are read on both sides of the instances. A restore loads its guest before
    it removes the image, and a suspend ends by publishing one, so a command in the
    middle of either is seen in one read or another.
    """
    machine_id = row.machine_id
    images = await runtime.list_images()
    instances = await runtime.list_instances()
    images = [*images, *await runtime.list_images()]
    phases = {i.phase: i.instance_id for i in instances if i.machine_id == machine_id}
    if "starting" in phases or any(i.machine_id == machine_id for i in images):
        return False
    code = KILLED_EXIT_CODE
    if "ready" in phases:
        code = await ended(runtime, phases["ready"], row.id)
    elif hasattr(runtime, "keep"):
        runtime.keep(row.id)  # its guest is gone, and the engine's id with it
    now = datetime.now(UTC)
    took = int((now - row.started_at).total_seconds() * 1000)
    ended_row = replace(row, exit_code=code, duration_ms=took)
    await store.write(lambda tx: tx.end_exec(ended_row, now), records=True)
    return True


async def ended(runtime: Runtime, instance_id: str, token: str) -> int:
    """The command's exit code once it has ended. Docker's engine says whether the
    exec ended, and Firecracker's agent whether the command it started has; for what
    neither knows, only the guest's kill can, by the token."""
    if hasattr(runtime, "end_orphan") and (
        code := await runtime.end_orphan(instance_id, token)
    ) is not None:
        return code
    spec = ExecSpec(kill_by_token(token), "/", {}, None, "agent", KILL_SECONDS)
    status = await (await runtime.exec(instance_id, spec)).wait()
    if status.exit_code != 0:  # the kill's 0 alone says nothing of it is left
        said = "did not finish" if status.timed_out else f"said {status.exit_code}"
        raise RuntimeUnavailable(f"the kill of {token} {said}: it may still run")
    return KILLED_EXIT_CODE


async def keep_killing(store: Store, runtime: Runtime, row: t.Exec) -> None:
    while True:
        try:
            if await kill_orphan(store, runtime, row):
                return
        except RuntimeUnavailable as error:
            logging.warning("orphan %s: %s", row.id, error.reason)
        await asyncio.sleep(KILL_RETRY_SECONDS)


async def kill_orphans(store: Store, runtime: Runtime, rows: list[t.Exec]) -> None:
    """Kills what a killed hostboxd left running. An instance outlives hostboxd."""
    await asyncio.gather(*(keep_killing(store, runtime, row) for row in rows))
