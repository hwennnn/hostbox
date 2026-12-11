"""The dirty limits hostbox sets for the whole host, and what they replaced, which
their file records in a comment, so an upgrade and a rollback carry it with them."""

import os
import re
import secrets
import shutil
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path

from hostbox.host.box import Box, Failed
from hostbox.host.units import DIRTY as NAMES
from hostbox.host.units import DIRTY_BACKGROUND_BYTES, DIRTY_BYTES

SET = (DIRTY_BYTES, DIRTY_BACKGROUND_BYTES)
KERNEL = (0, 0, 20, 10)
FILE = "/etc/sysctl.d/90-hostbox.conf"
RECORD = re.compile(r"^# replaced: (.*)$", re.M)
SETTING = re.compile(r"vm\.(dirty_\w+)\s*=\s*(\d+)")
UNKNOWN = "What they replaced is unknown, since hostbox holds no whole record of it"
DEFAULT = "the kernel's defaults, vm.dirty_ratio 20 percent and vm.dirty_background_\
ratio 10 percent"
ROOM = 1152 * 2**20  # the write's 128 MiB, and 1 GiB beside it
WRITE = "a buffered write of 128 MiB in a cgroup of 32 MiB, at 50 MiB/s through fsync,"
CHECK = """f="$1/.hostbox-dirty-check-$2"
timeout 45 systemd-run --wait --collect --unit="hostbox-dirty-check-$2" \\
  -p RuntimeMaxSec=30 -p MemoryMax=32M -p MemorySwapMax=0 -p UMask=0077 \\
  -p "IOWriteBandwidthMax=$1 52428800" -p "ExecStopPost=rm -f $f" \\
  sh -c 'g="/sys/fs/cgroup$(cut -d: -f3- /proc/self/cgroup)"
    grep -q "wbps=52428800" "$g/io.max" && grep -qx 33554432 "$g/memory.max" || exit 3
    exec dd if=/dev/urandom of="$0" bs=1M count=128 conv=excl,fsync status=none' "$f" \\
  2>&1 |
  sed -n 's/^Finished with result: //p'"""
FIX = "sudo hostbox host install --from RELEASE"
UNMEASURED = f"whether this kernel needs them is not measured: {FIX} "
UNMEASURED += "--measure-dirty-limits measures it, and keeps them only if needed"
GUARD = "hostbox-dirty-restore"
ARRANGED = ("systemd-run", f"--unit={GUARD}", "--on-active=60", "--collect")
ARRANGED += ("--timer-property=AccuracySec=1s",)  # else up to a minute late


def paired(values: Sequence[int]) -> bool:
    return tuple(values[:2]) == SET


def measure(box: Box, now, text: str, folder: str):
    """Whether the kernel holds a cgroup's buffered writes, by the cgroup's own kill
    count, or None and why; never from a write that ran under hostbox's pair."""
    token = secrets.token_hex(4)
    written = box.at(folder) / f".hostbox-dirty-check-{token}"
    try:
        if os.path.lexists(written):  # not this run's: never written to or removed
            return None, f"{written} is there already, so it is not measured"
        if shutil.disk_usage(box.at(folder)).free < ROOM:
            return None, "too little room to measure"
        if pair := paired(now):
            box.run((*ARRANGED, *command(now).split()))
    except OSError as why:
        return None, f"{folder} cannot be measured ({why})"
    except Failed as why:
        return None, f"no timer could be set to put the dirty limits back ({why})"
    if pair and (before := replaced(text)) is None:
        box.steps.say(f"{FILE} records nothing they replaced, so the check runs under "
                      f"the kernel's defaults, {worded(KERNEL)}.")  # fmt: skip
    try:
        if pair:
            box.run(command(before or KERNEL).split())
        before = running(box.root)
        check = ("sh", "-c", CHECK, "sh", folder, token)
        out = box.run(check).strip() if before and not paired(before) else ""
        under = (before, running(box.root))
    except Failed as why:
        return None, str(why)
    finally:  # the unit's ExecStopPost may not run, as for a writer the kernel killed
        with suppress(OSError):
            written.unlink(missing_ok=True)
        if pair:
            box.run(command(now).split())
            box.run(("systemctl", "stop", f"{GUARD}.timer"))
    if not all(under) or any(map(paired, under)):
        return None, "the write would have run under hostbox's dirty limits"
    held = {"success": True, "oom-kill": False}.get(out)
    return held, f"the check ended in {out or 'nothing'}"


def found(held: bool) -> str:
    if held:
        return f"{WRITE} finished, so this kernel holds a cgroup's writes in its memory"
    return f"{WRITE} got its writer killed"


def measuring(decides: bool) -> str:
    said = f"Once you confirm, measures, by {WRITE[:-1]} for at most 30 seconds to a "
    said += "file in /var/lib/hostbox it removes, whether the kernel holds a machine's "
    if not decides:
        return f"{said}writes; the flag given decides the dirty limits."
    said += "writes: where the writer is killed it sets vm.dirty_bytes to 64 MiB and "
    said += "vm.dirty_background_bytes to 16 MiB, else leaves them, though where it "
    return f"{said}cannot tell a machine's write larger than its memory may get its \
writer killed: --dirty-limits sets them."


def found_line(facts) -> str:
    """What an install or an upgrade says it measured, and what that leaves."""
    held, on, was = facts.dirty_held, facts.dirty_limits, paired(facts.dirty)
    if held is None:
        stays = was and on and sets(facts.dirty_file)
        return f"hostbox's dirty limits stay; {UNMEASURED}." if stays else ""
    said, again = f"Measured: {found(held)}", f"{FIX} --dirty-limits sets them"
    if held and on:
        why = f"they are not needed here: {FIX} --no-dirty-limits removes them"
        verb = "stay" if was else "are set"
        return f"{said}; hostbox's dirty limits {verb}, though {why}."
    if on:
        return f"{said}, so hostbox {'keeps' if was else 'sets'} the dirty limits."
    if was:
        removes = f"{said}; hostbox removes its dirty limits"
        return f"{removes}." if held else f"{removes}, though {again} again."
    if held:
        return f"{said}; hostbox leaves the dirty limits as they are."
    return f"{said}; the dirty limits stay off, and {again}."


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


def row(text: str, now: Sequence[int], installed: bool, held=None) -> tuple[bool, str]:
    said = f"{worded(now)} for the whole host"
    if not installed:
        why = "measures whether this kernel holds a machine's buffered writes"
        return True, f"{said}: the installer {why}, and sets them only where not"
    wants = settings(text)
    if wants == () and tuple(now[:2]) == SET:
        return True, f"{said}, hostbox's until the next boot, though {FILE} sets none"
    leaves = f"{said}; hostbox leaves them as they are"
    if wants == () and held is not None:
        if held:
            return True, f"{leaves}, since {found(True)}"
        return False, f"{leaves}, though {found(False)}: {FIX} --dirty-limits sets them"
    if wants == ():
        return True, leaves
    if wants is None:
        fix = "the installer run again writes it afresh"
        return False, f"{said}, and {FILE} does not read as one whole setting: {fix}"
    if holding(now) != holding(wants):
        fix = f"so another setting changed them: sudo sysctl -p {FILE} sets them again"
        return False, f"{said}, not what {FILE} sets, {worded(wants)}, {fix}"
    before = replaced(text)
    if held:
        back = f"puts back {worded(before)}" if before else f"sets {DEFAULT}"
        fix = f"{FIX} --no-dirty-limits removes them and {back}"
        needless = f"{found(True)}; they are not needed here"
        return False, f"{said}, as {FILE} sets them, though {needless}, and {fix}"
    if before is None and (held is not None or not paired(now)):
        return True, f"{said}, as {FILE} sets them. {unknown()}"
    said += f", as {FILE} sets them"
    said += f"; they replaced {worded(before)}" if before else ""
    return True, said if held is not None else f"{said}; {UNMEASURED}"


def unknown() -> str:
    defaults = f"the kernel's defaults are {worded(KERNEL)}"
    return f"{UNKNOWN}; {defaults}, which sudo {command(KERNEL)} puts back now."


def put_back(
    run: Callable[[Sequence[str]], str],
    text: str | None,
    now: Sequence[int] | None,
    asked: bool = False,
) -> str:
    """What an uninstall says of the dirty limits, once it puts back what they
    replaced where the running values are still exactly hostbox's; or, for an owner
    who asked for them to go, the kernel's defaults where nothing records what."""
    if text is None or now is None or not (sets(text) or tuple(now[:2]) == SET):
        return ""
    before, ours = replaced(text), f"hostbox's dirty limits, {worded(now)}, stay"
    ours += " in force for the whole host until the next boot"
    if tuple(now[:2]) != SET:
        if before and holding(now) == holding(before):
            return ""
        now_said = f"The dirty limits are {worded(now)} now"
        return f"{now_said}, not the pair hostbox sets, so they stay."
    if before is None and not asked:
        return f"{ours}. {unknown()}"
    if before is not None and tuple(before[:2]) == SET:
        return ""
    what, back = "puts back what was there", "Set "
    if before is None:
        what, before = "sets the kernel's defaults", KERNEL
        back += f"{DEFAULT}, for the whole host in place of hostbox's dirty limits; "
        back += "hostbox holds no record of the values before them, and an owner who "
        back += "had others sets them with sudo sysctl -w vm.dirty_ratio=PERCENT "
        back += "vm.dirty_background_ratio=PERCENT."
    else:
        back = f"Put {worded(before)} back for the whole host, as before hostbox."
    try:
        run(command(before).split())
    except Failed as why:
        return (f"Setting {worded(before)} failed part way ({why}), so the dirty "
                f"limits may be part hostbox's and part those; sudo {command(before)} "
                f"{what}.")  # fmt: skip
    return back
