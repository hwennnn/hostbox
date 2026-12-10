import os
import signal
import sys
from time import monotonic, sleep

from hostbox.cli.commands import show, table
from hostbox.cli.terminal import inert
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import dirs
from hostbox.lock import holder

RESTING = ("stopped", "suspended", "error", "deleted")
STOP_MACHINES_SECONDS = 120
STOP_HOSTBOXD_SECONDS = 15
POLL_SECONDS = 0.1


def up(_: None, args) -> int:
    from hostbox.daemon import CannotStart
    from hostbox.daemon import up as serve

    try:
        started = serve(args.runtime, args.detach)
    except CannotStart as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return why.code
    if started:
        show(args, started, f"hostboxd running on {started['url']}")
    return 0


def moving(client: Client) -> list[str]:
    deadline = monotonic() + STOP_MACHINES_SECONDS
    while True:
        machines = client.machines()
        for machine in machines:
            if machine["state"] == "running" and not machine["operationId"]:
                client.act(machine["id"], "stop")
        left = [m["name"] for m in machines if m["state"] not in RESTING]
        if not left or monotonic() > deadline:
            return left
        sleep(POLL_SECONDS)


def answers(client: Client) -> bool:
    try:
        client.healthz()
    except HostboxError:
        return False
    return True


def down(_: None, args) -> int:
    client, run = Client.from_env(), dirs().run
    path = run / "hostboxd.pid"
    if (pid := holder(path)) is None:
        if answers(client):
            said = f"hostbox: a hostboxd answers at {client.url}, but it holds no lock"
            print(inert(f"{said} on {path}; nothing stopped"), file=sys.stderr)
            return 1
        show(args, {"stopped": False}, "hostboxd is not running.")
        return 0
    here = (run / "hostboxd.url").read_text()
    if client.url != here:
        said = f"down stops this host's hostboxd at {here}"
        print(inert(f"hostbox: {said}"), file=sys.stderr)
        said = f"HOSTBOX_URL is {client.url}; nothing stopped"
        print(inert(f"hostbox: {said}"), file=sys.stderr)
        return 2
    left = [] if args.keep else moving(client)
    if left:
        said = f"hostbox: still not stopped: {', '.join(left)}; hostboxd stays up"
        print(inert(said), file=sys.stderr)
        return 1
    os.kill(pid, signal.SIGTERM)
    deadline = monotonic() + STOP_HOSTBOXD_SECONDS
    while holder(path) is not None:
        if monotonic() > deadline:
            print(inert(f"hostbox: hostboxd (pid {pid}) did not stop"), file=sys.stderr)
            return 1
        sleep(POLL_SECONDS)
    show(args, {"stopped": True}, "hostboxd stopped.")
    return 0


def summary(state: dict) -> str:
    slots, queue = state["slots"], state["queue"]
    return (
        f"{slots['held']} of {slots['maxInstances']} slots, "
        f"{slots['memReservedMiB']} of {slots['memBudgetMiB']} MiB, "
        f"{slots['vcpusReserved']} of {slots['vcpuBudget']} vCPUs, "
        f"{queue['interactive'] + queue['batch']} queued"
        + (", draining" if state["draining"] else "")
    )  # fmt: skip


def status(client: Client, args) -> None:
    health, host, state = client.healthz(), client.host(), client.pool()
    wall = host["isolation"]["statement"].splitlines()[0]
    text = table([
        ("hostboxd:", f"up at {client.url}, version {health['version']}"),
        ("host:", f"{host['hostname']}, {host['arch']}"),
        ("runtime:", host["runtime"]["kind"]),
        ("isolation:", wall.removeprefix("Isolation: ")),
        ("pool:", summary(state)),
    ])  # fmt: skip
    show(args, {"hostboxd": health, "host": host, "pool": state}, text)


def pool(client: Client, args) -> None:
    state = client.pool()
    counts = ", ".join(f"{n} {name}" for name, n in state["machines"].items())
    broken = f"invariant violations: {state['invariantViolations']}"
    show(args, state, f"{summary(state)}\nmachines: {counts}\n{broken}")
