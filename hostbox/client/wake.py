from collections.abc import Callable
from time import monotonic

from hostbox.client.client import Client, HostboxError

WAKES = {"stopped": "start", "suspended": "resume"}
FRESH = (
    "{} could not resume its saved memory, so it started fresh from its disk: "
    "what ran in it when it was suspended is gone"
)


def _lost_its_memory(row: dict) -> bool:
    """Stopped by a failed resume and not run since. Times are whole seconds, and
    a start in the second its resume failed reads as run since."""
    error = row.get("lastError") or {}
    lost = error.get("code") in ("resume_failed", "image_missing")
    return lost and (row.get("readyAt") or "") < (error.get("at") or "")


def woken(
    client: Client, machine: str, call: Callable, seconds: float | None,
    told: Callable[[str], None] | None = None,
):  # fmt: skip
    """Make the call, and if a stopped or suspended machine refuses it, start or resume
    it and make the call once more. All of it shares seconds, and a wake still running
    at the end is answered as its operation. The API never wakes a machine."""
    deadline = None if seconds is None else monotonic() + seconds

    def left() -> float | None:
        return None if deadline is None else max(0.0, deadline - monotonic())

    try:
        return call(left())
    except HostboxError as error:
        action, row = None, {}
        if error.code == "machine_not_running":
            row = client.machine(machine)
            action = WAKES.get(row["state"])
        if action is None:
            raise
    woke = client.settle(client.act(machine, action), left())
    if "machineId" in woke:
        return woke
    if told and action == "start" and _lost_its_memory(row):
        told(FRESH.format(machine))
    return call(left())
