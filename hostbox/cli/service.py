import os
import signal
import sys
from time import monotonic, sleep

from hostbox.cli.commands import show, table
from hostbox.cli.terminal import inert
from hostbox.client.client import DEFAULT_URL, Client, HostboxError, daemon_identity
from hostbox.client.hosts import load, on_this_machine, plain_loopback, same_server
from hostbox.dirs import INSTALL, NAMES, dirs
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


def answers(client: Client, *, timeout=None) -> bool:
    try:
        client.request("GET", "/healthz", budget=0, timeout=timeout)
    except HostboxError:
        return False
    return True


def refused() -> int:
    print("hostbox: cannot verify selected daemon; nothing stopped", file=sys.stderr)
    return 2


def down(_: None, args) -> int:
    if dirs().run == INSTALL.run and INSTALL.config.is_dir() and os.geteuid():
        # The service is root's, and its machines the owner's: no group reaches both.
        overrides = (*NAMES, "HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN")
        if any(os.environ.get(key) for key in overrides):
            said = "verify the selected host before stopping the local service"
            print(f"hostbox: {said}", file=sys.stderr)
            return 3
        said = "hostbox: down stops this host's service, which takes root: run "
        typed = ["sudo", "hostbox", "down", *(["--keep"] if args.keep else [])]
        print(said + " ".join(typed), file=sys.stderr)
        return 3
    where = dirs()
    path = where.run / "hostboxd.pid"
    try:
        pid = holder(path)
    except PermissionError:
        raise  # The CLI reports permission_denied without suggesting a new target.
    except (OSError, ValueError):
        return refused()
    if pid is None:
        requested = os.environ.get("HOSTBOX_URL") or DEFAULT_URL
        if not plain_loopback(requested):
            return refused()
        if answers(Client(requested, None), timeout=2):
            said = "hostbox: daemon answers without a lock; nothing stopped"
            print(said, file=sys.stderr)
            return 1
        show(args, {"stopped": False}, "hostboxd is not running.")
        return 0
    url = os.environ.get("HOSTBOX_URL", "")
    identity = daemon_identity(where, url)
    if not identity or identity[1] != pid:
        return refused()
    if name := os.environ.get("HOSTBOX_HOST"):
        try:
            saved = load(name)
            if not (on_this_machine(saved) and plain_loopback(saved["address"])
                    and same_server(saved["address"], identity[0])):
                return refused()
        except (OSError, ValueError, HostboxError):
            return refused()
    left = []
    if not args.keep:
        client = Client.from_env()
        if not same_server(client.url, identity[0]):
            return refused()
        if daemon_identity(where, url) != identity:
            return refused()
        left = moving(client)
    if left:
        said = f"hostbox: still not stopped: {', '.join(left)}; hostboxd stays up"
        print(inert(said), file=sys.stderr)
        return 1
    if daemon_identity(where, url) != identity:
        return refused()
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return refused()
    deadline = monotonic() + STOP_HOSTBOXD_SECONDS
    while True:
        try:
            if holder(path) is None:
                break
        except (OSError, ValueError):
            print("hostbox: cannot verify shutdown", file=sys.stderr)
            return 1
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
