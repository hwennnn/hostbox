"""The isolation suite's last line: what held, what failed, and what was never shown.
A contained test takes the `lab` fixture; a control does not."""

import os

from hostbox.isolation.lab import ROOMLESS

__all__ = [
    "pytest_itemcollected", "pytest_runtest_logreport", "pytest_sessionfinish",
    "pytest_unconfigure",
]  # fmt: skip

STRICT = "HOSTBOX_ISOLATION_STRICT"
WORDS = {
    "row": ("isolation", "held", "unproven"),
    "control": ("controls", "harmed", "unshown"),
}
kinds: dict[str, str] = {}
seen: dict[str, tuple[str, str]] = {}
said: list[str] = []
short: set[str] = set()  # skipped with no room, which a release's evidence lacks


def pytest_itemcollected(item):
    if item.path.name == "test_attacks.py":
        kinds[item.nodeid] = "row" if "lab" in item.fixturenames else "control"


def pytest_runtest_logreport(report):
    if not (kind := kinds.get(report.nodeid)):
        return
    if report.failed:
        seen[report.nodeid] = (kind, "failed")
    elif seen.get(report.nodeid, ("", ""))[1] == "failed":
        return
    elif report.skipped:
        reason = report.longrepr[2].removeprefix("Skipped: ")
        doubt = reason.startswith(("unproven", "unshown"))
        seen[report.nodeid] = (kind, "doubt" if doubt else "skipped")
        if reason.startswith(ROOMLESS):
            short.add(report.nodeid)
    elif report.when == "call":
        seen[report.nodeid] = (kind, "passed")


def counted() -> tuple[str, int]:
    parts, doubts = [], 0
    for kind, (title, passed, doubt) in WORDS.items():
        outcomes = [outcome for k, outcome in seen.values() if k == kind]
        doubts += outcomes.count("doubt")
        names = ((passed, "passed"), ("failed", "failed"), (doubt, "doubt"),
                 ("skipped", "skipped"))  # fmt: skip
        counts = ", ".join(f"{outcomes.count(o)} {name}" for name, o in names)
        parts.append(f"{title}: {counts}")
    return "; ".join(parts) + ".", doubts


def pytest_sessionfinish(session, exitstatus):
    if not seen:
        return
    line, doubts = counted()
    if (doubts or short) and os.environ.get(STRICT) == "1":
        line += f" {STRICT}=1: a row or a control not shown fails."
        if session.exitstatus == 0:
            session.exitstatus = 1
    said.append(line)


def pytest_unconfigure(config):
    """After pytest's own summary, so this is the run's last line."""
    for line in said:
        print(line, flush=True)
