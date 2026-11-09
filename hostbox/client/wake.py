from collections.abc import Callable
from time import monotonic

from hostbox.client.client import Client, HostboxError

WAKES = {"stopped": "start", "suspended": "resume"}


def woken(client: Client, machine: str, call: Callable, seconds: float | None):
    """Make the call, and if a stopped or suspended machine refuses it, start or resume
    it and make the call once more. All of it shares seconds, and a wake still running
    at the end is answered as its operation. The API never wakes a machine."""
    deadline = None if seconds is None else monotonic() + seconds

    def left() -> float | None:
        return None if deadline is None else max(0.0, deadline - monotonic())

    try:
        return call(left())
    except HostboxError as error:
        action = None
        if error.code == "machine_not_running":
            action = WAKES.get(client.machine(machine)["state"])
        if action is None:
            raise
    woke = client.settle(client.act(machine, action), left())
    return woke if "machineId" in woke else call(left())
