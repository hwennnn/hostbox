"""Start or resume a machine and report loss of saved memory."""

from collections.abc import Callable
from time import monotonic, sleep

from hostbox.client.client import Client, HostboxError

WAKES = {"stopped": "start", "suspended": "resume"}
UNDER_WAY = {"starting": "start", "resuming": "resume"}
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


def _wake(client: Client, row: dict) -> dict | None:
    """The start or resume that wakes the machine: one this call asks for, or one
    under way, which another call may have asked for. None when nothing wakes it,
    as for a machine being deleted. A machine running by now is the row itself. An
    operation the caller may not read, such as another token's for a `machine`
    token, is joined by watching the machine instead: only its type comes back, even
    when the wake ended before the watch began."""
    if row["state"] == "running":
        return row
    action, ongoing = WAKES.get(row["state"]), row.get("operationId")
    if action:
        try:
            return client.act(row["id"], action)
        except HostboxError as error:
            ongoing = error.error.get("operationId")
            if error.code != "operation_conflict" or not ongoing:
                raise
    if not ongoing:
        return None
    try:
        operation = client.request("GET", f"/v1/operations/{ongoing}")
    except HostboxError as error:
        if error.code != "not_found":
            raise
        now = client.machine(row["id"])
        if now["state"] == "running":  # the wake ended between the two reads
            kind = (WAKES | UNDER_WAY).get(row["state"])
            return {"watch": kind} if kind else now
        kind = UNDER_WAY.get(now["state"])
        return {"watch": kind} if kind else None
    return operation if operation["type"] in WAKES.values() else None


def _watched(client: Client, machine: str, left: Callable) -> bool:
    """Whether the machine came up: read until it is no longer starting or resuming,
    or left runs out."""
    pause = 0.05
    while (state := client.machine(machine)["state"]) in ("starting", "resuming"):
        if left() == 0:
            return False
        sleep(pause if left() is None else min(pause, left()))
        pause = min(pause * 2, 1.0)
    return state == "running"


def woken(
    client: Client, machine: str, call: Callable, seconds: float | None,
    told: Callable[[str], None] | None = None,
    noted: Callable[[dict], None] | None = None,
):  # fmt: skip
    """Make the call, and if a stopped or suspended machine refuses it, start or resume
    it, or wait for the start or resume under way, and make the call once more. call
    takes the seconds left and the machine to name: machine first, then the id it was
    read as, so a rename meanwhile moves neither the wake nor the call. All of it
    shares seconds, and a wake still running at the end is answered as its operation,
    or, when the caller may not read that operation, by the call's own refusal. noted
    hears which wake the call waited for, and for how long. The API never wakes a
    machine."""
    deadline = None if seconds is None else monotonic() + seconds

    def left() -> float | None:
        return None if deadline is None else max(0.0, deadline - monotonic())

    try:
        return call(left(), machine)
    except HostboxError as error:
        if error.code != "machine_not_running":
            raise
        began, row = monotonic(), client.machine(machine)
        wake = _wake(client, row)
        if wake is None:
            raise
    said = {}
    if "watch" in wake and _watched(client, row["id"], left):
        said = {"type": wake["watch"]}
    elif "machineId" in wake:
        if "machineId" in (woke := client.settle(wake, left())):
            return woke
        said = {"type": wake["type"], "operationId": wake["id"]}
    if noted and said:
        noted(said | {"waitedMs": round((monotonic() - began) * 1000)})
    if told and said.get("type") == "start" and _lost_its_memory(row):
        told(FRESH.format(machine))
    return call(left(), row["id"])
