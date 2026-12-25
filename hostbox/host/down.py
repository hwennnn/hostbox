"""Why an installed hostboxd is not running, read from what systemd already keeps:
the unit's last result, and that run's own lines in the journal."""

import signal
from collections.abc import Callable, Sequence

from hostbox.host.box import Failed
from hostbox.host.units import REFUSED

Run = Callable[[Sequence[str]], str]
SHOW = (
    "systemctl", "show", "hostboxd",
    "-p", "ActiveState,SubState,Result,ExecMainStatus,InvocationID",
)  # fmt: skip
REFUSAL = "hostboxd refused to start, and stays down until started"
JOURNAL = "journalctl -u hostboxd says why"
STOPPED = "it starts at boot, or with sudo systemctl start hostboxd"


def asked(run: Run, argv: Sequence[str]) -> str:
    try:
        return run(argv)
    except Failed:
        return ""


def refusal(run: Run, invocation: str) -> str:
    """The line hostbox up printed on that run, from that run's lines alone."""
    lines = asked(run, (
        "journalctl", f"_SYSTEMD_INVOCATION_ID={invocation}", "-o", "cat", "--no-pager",
    )).splitlines() if invocation else []  # fmt: skip
    said = [line for line in lines if line.startswith("hostbox: ")]
    return said[-1].removeprefix("hostbox: ") if said else ""


def ended(status: str) -> str:
    try:
        return signal.Signals(int(status)).name
    except ValueError:
        return f"signal {status}"


def why_down(run: Run, root: bool) -> str:
    """One line, or nothing while hostboxd runs."""
    shown = dict(line.partition("=")[::2] for line in asked(run, SHOW).splitlines())
    active, result = shown.get("ActiveState", ""), shown.get("Result", "")
    status = shown.get("ExecMainStatus", "")
    again = shown.get("SubState") == "auto-restart"
    then = ", and systemd starts it again" if again else f"; {JOURNAL}"
    if active in ("", "active", "reloading", "deactivating"):
        return ""
    if active == "activating" and not again:
        return "hostboxd is starting"
    if result == "exit-code" and status == str(REFUSED):
        if line := refusal(run, shown.get("InvocationID", "")):
            return f"{REFUSAL}: {line}"
        return f"{REFUSAL}; " + (JOURNAL if root else "run this with sudo to read why")
    if result in ("signal", "core-dump"):
        return f"hostboxd ended on {ended(status)}{then}"
    if result == "exit-code":
        return f"hostboxd exited with status {status}{then}"
    if result == "success":
        return f"hostboxd was stopped: {STOPPED}"
    return f"hostboxd failed ({result}); {JOURNAL}"
