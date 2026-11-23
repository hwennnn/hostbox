"""The dirty limits hostbox sets for the whole host, and what they replaced, which
their file records in a comment, so an upgrade and a rollback carry it with them."""

import re
from collections.abc import Callable, Sequence
from pathlib import Path

from hostbox.host.box import Failed
from hostbox.host.units import DIRTY as NAMES
from hostbox.host.units import DIRTY_BACKGROUND_BYTES, DIRTY_BYTES

SET = (DIRTY_BYTES, DIRTY_BACKGROUND_BYTES)
KERNEL = (0, 0, 20, 10)
FILE = "/etc/sysctl.d/90-hostbox.conf"
RECORD = re.compile(r"^# replaced: (.*)$", re.M)
SETTING = re.compile(r"vm\.(dirty_\w+)\s*=\s*(\d+)")
UNKNOWN = "What they replaced is unknown, since hostbox holds no whole record of it"


def whole(values: Sequence[int]) -> tuple[int, ...] | None:
    """The four values where they are one whole state: both limits in bytes, or both
    in percent with the background one no higher; else None."""
    b, background, ratio, background_ratio = values
    if ratio == background_ratio == 0 and 0 < b < 2**40 and 0 < background < 2**40:
        return tuple(values)
    percent = b == background == 0 < background_ratio <= ratio <= 100
    return tuple(values) if percent else None


def replaced(text: str) -> tuple[int, ...] | None:
    """The one record, of exactly the four values, each said once; else None."""
    found = RECORD.findall(text)
    pairs = [pair.split("=", 1) for pair in found[0].split()] if len(found) == 1 else []
    try:
        values = dict(pairs)
        if len(pairs) != len(values) or set(values) != set(NAMES):
            return None
        return whole([int(values[name]) for name in NAMES])
    except ValueError:
        return None


def recorded(text: str | None, running: Sequence[int], on: bool) -> tuple | None:
    """The file's record, written once and kept; else the running values where none
    is hostbox's, which the run changes, or where hostbox never ran; else none, since
    values partly hostbox's are a run cut short, not what was there, and an install
    whose file sets the limits with no record, or is lost, replaced them long ago."""
    ours = [running[i] == SET[i] for i in (0, 1)]
    if text is not None and RECORD.search(text):
        return replaced(text) if on or any(ours) else None
    if text is not None and (not text.strip() or sets(text)):
        return None
    if not any(ours):
        return whole(running) if on else None
    return whole(running) if all(ours) and text is None else None


def settings(text: str) -> tuple[int, ...] | None:
    """The four values the file sets as one whole state, () where it sets none, or
    None where it cannot be read as one."""
    lines = [s for line in text.splitlines() if (s := line.strip()).startswith("vm.")]
    found = dict(m.groups() for line in lines if (m := SETTING.fullmatch(line)))
    if len(found) != len(lines) or set(found) not in ({*NAMES[:2]}, {*NAMES[2:]}):
        return None if lines else ()
    return whole([int(found.get(name, 0)) for name in NAMES])


def sets(text: str) -> bool:
    return settings(text) != ()


def holding(values: Sequence[int]) -> list[tuple[str, int]]:
    """The two limits in force: each in bytes where that is set, or else its ratio."""
    return [
        (NAMES[i], values[i]) if values[i] else (NAMES[i + 2], values[i + 2])
        for i in (0, 1)
    ]


def worded(values: Sequence[int]) -> str:
    def amount(name: str, value: int) -> str:
        if "ratio" in name:
            return f"{value} percent"
        return f"{value >> 20} MiB" if value % 2**20 == 0 else f"{value} bytes"

    return " and ".join(f"vm.{name} {amount(name, v)}" for name, v in holding(values))


def command(values: Sequence[int]) -> str:
    return "sysctl -w " + " ".join(f"vm.{name}={v}" for name, v in holding(values))


def running(root: Path) -> tuple[int, ...] | None:
    try:
        return tuple(int((root / "proc/sys/vm" / name).read_text()) for name in NAMES)
    except (OSError, ValueError):
        return None


def done_line(facts, changed: Sequence[str], text: str = "") -> str:
    """What an install that changed the running values says it set, and whether an
    uninstall puts back what was there: only what the file `text` records."""
    if FILE not in changed or not facts.dirty_limits or tuple(facts.dirty[:2]) == SET:
        return ""
    said = f"Set {worded((*SET, 0, 0))} for the whole host"
    if before := replaced(text):
        back = "hostbox host uninstall puts those back"
        return f"{said}, in place of {worded(before)}; {back}."
    there = f"what was there, {worded(facts.dirty)}, is not recorded"
    return f"{said}; {there}, so hostbox host uninstall does not put it back."


def row(text: str, now: Sequence[int], installed: bool) -> tuple[bool, str]:
    said = f"{worded(now)} for the whole host"
    if not installed:
        return True, f"{said}: the installer sets them only where nothing else runs"
    wants = settings(text)
    if wants == () and tuple(now[:2]) == SET:
        return True, f"{said}, hostbox's until the next boot, though {FILE} sets none"
    if wants == ():
        return True, f"{said}; hostbox leaves them as they are"
    if wants is None:
        fix = "the installer run again writes it afresh"
        return False, f"{said}, and {FILE} does not read as one whole setting: {fix}"
    if holding(now) != holding(wants):
        fix = f"so another setting changed them: sudo sysctl -p {FILE} sets them again"
        return False, f"{said}, not what {FILE} sets, {worded(wants)}, {fix}"
    before = replaced(text)
    if before is None:
        return True, f"{said}, as {FILE} sets them. {unknown()}"
    return True, f"{said}, as {FILE} sets them; they replaced {worded(before)}"


def unknown() -> str:
    defaults = f"the kernel's defaults are {worded(KERNEL)}"
    return f"{UNKNOWN}; {defaults}, which sudo {command(KERNEL)} puts back now."


def put_back(
    run: Callable[[Sequence[str]], str], text: str | None, now: Sequence[int] | None
) -> str:
    """What an uninstall says of the dirty limits, once it puts back what they
    replaced where the running values are still exactly hostbox's."""
    if text is None or now is None or not (sets(text) or tuple(now[:2]) == SET):
        return ""
    before, ours = replaced(text), f"hostbox's dirty limits, {worded(now)}, stay"
    ours += " in force for the whole host until the next boot"
    if tuple(now[:2]) != SET:
        if before and holding(now) == holding(before):
            return ""
        now_said = f"The dirty limits are {worded(now)} now"
        return f"{now_said}, not the pair hostbox sets, so they stay."
    if before is None:
        return f"{ours}. {unknown()}"
    if tuple(before[:2]) == SET:
        return ""
    try:
        run(command(before).split())
    except Failed as why:
        return f"{ours} ({why}); sudo {command(before)} puts back what was there."
    return f"Put {worded(before)} back for the whole host, as before hostbox."
