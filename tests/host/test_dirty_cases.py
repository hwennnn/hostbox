"""What each run does to the dirty limits: the running values, the file, the config,
and the one sentence it says."""

from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at
from test_dirty_check import ASKED, HELD, KILLED, PLAIN, config, measured
from test_dirty_said import AFTER, BUSY, OURS

from hostbox.host import dirty
from hostbox.host import install as host
from hostbox.host.checks import report
from hostbox.host.install import Options
from hostbox.host.units import dirty_file

OWN = (0, 0, 40, 15)  # not the kernel's defaults, so a put-back record shows
OFF, ON = Options(dirty_limits=False), Options(dirty_limits=True)
UNMEASURED = "hostbox's dirty limits stay; whether this kernel needs them is not "
KEPT = "Measured: a buffered write of 128 MiB in a cgroup of 32 MiB, at 50 MiB/s "
REMOVES = "this kernel holds a cgroup's writes in its memory; hostbox removes its"
DEFAULTS = (
    "Set the kernel's defaults, vm.dirty_ratio 20 percent and vm.dirty_background_"
    "ratio 10 percent, for the whole host in place of hostbox's dirty limits; hostbox "
    "holds no record of the values before them, and an owner who had others sets "
    "them with sudo sysctl -w vm.dirty_ratio=PERCENT vm.dirty_background_ratio=PERCENT."
)
SET = "Set vm.dirty_bytes 64 MiB and vm.dirty_background_bytes 16 MiB for the whole "
PUT = "Put vm.dirty_ratio 40 percent and vm.dirty_background_ratio 15 percent back"
CASES = {  # start, check's answer, options, newer: running, sets, config, said
    "first, held": ("new", HELD, None, 0, OWN, False, (False, True),
                    "in its memory; hostbox leaves the dirty limits as they are."),
    "first, killed": ("busy", KILLED, None, 0, OURS, True, (True, False),
                      "got its writer killed, so hostbox sets the dirty limits."),
    "first, unknown": ("busy", "timeout\n", None, 0, OWN, False, (False, None),
                       "in timeout, so it decides nothing."),
    "rerun keeps": ("record", HELD, None, 0, OURS, True, (True, None), UNMEASURED),
    "upgrade keeps": ("bare", HELD, None, 1, OURS, True, (True, None), UNMEASURED),
    "held, record": ("record", HELD, ASKED, 0, OWN, False, (False, True), PUT),
    "held, bare": ("bare", HELD, ASKED, 1, dirty.KERNEL, False, (False, True),
                   DEFAULTS),
    "killed": ("record", KILLED, ASKED, 0, OURS, True, (True, False),
               "got its writer killed, so hostbox keeps the dirty limits."),
    "unknown": ("bare", "timeout\n", ASKED, 0, OURS, True, (True, None),
                "in timeout, so it decides nothing."),
    "off, record": ("record", HELD, OFF, 0, OWN, False, (False, None), PUT),
    "off, bare": ("bare", HELD, OFF, 1, dirty.KERNEL, False, (False, None), DEFAULTS),
    "on": ("off", HELD, ON, 0, OURS, True, (True, True), SET),
}  # fmt: skip


def started(box, machine, release, start):
    """A host fresh, or installed with the pair and a record or none, or with it off."""
    box, kernel = measured(box, machine, "", OWN)
    facts = replace(PLAIN, dirty=OWN) if start == "new" else replace(BUSY, dirty=OWN)
    if start in ("new", "busy"):
        return box, kernel, facts
    kernel.answer = HELD if start == "off" else ""
    host.install(box, release, facts, OFF if start == "off" else ON)
    if start == "bare":  # as a release that recorded nothing wrote it
        file = box.at(dirty.FILE)
        file.write_text(dirty.RECORD.sub("# an older release", file.read_text()))
    text = box.at(dirty.FILE).read_text()
    return box, kernel, replace(AFTER, dirty=kernel.now(), dirty_file=text)


@pytest.mark.parametrize("case", CASES)
def test_each_run_says_what_it_did_to_the_dirty_limits(
    box, machine, release, tmp_path, capsys, case
):
    start, answer, options, newer, running, sets, (on, held), said = CASES[case]
    box, kernel, facts = started(box, machine, release, start)
    kernel.answer, given = answer, release
    if newer:
        given = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    capsys.readouterr()
    done = host.install(box, given, facts, options, lambda lines: True)
    text = box.at(dirty.FILE).read_text()
    out = capsys.readouterr().err + dirty.done_line(done.facts, done.changed, text)
    assert kernel.now() == running and dirty.sets(text) is sets
    assert (config(machine).get("dirty_limits", True), config(machine).get(
        "writes_held")) == (on, held)  # fmt: skip
    assert said in " ".join(out.split()), out
    assert "puts back now" not in out and "until the next boot" not in out
    assert ("leaves the dirty limits as they are" in out) is (case == "first, held")
    assert (REMOVES in out) is (case.startswith("held"))


@pytest.mark.parametrize("record", [OWN, None])
def test_doctor_names_the_command_the_upgrade_names_for_the_pair(record):
    text = dirty_file(True, record)
    facts = replace(FACTS, install_id="x", dirty=OURS, dirty_file=text)
    row = next(r for r in report(facts).findings if r.check == "Dirty limits").said
    upgrade = dirty.found_line(replace(facts, dirty_limits=True))
    fix = f"{dirty.FIX} --measure-dirty-limits"
    assert fix in row and fix in upgrade and "sysctl -w" not in row
    held = report(replace(facts, dirty_held=True)).findings
    row = next(r for r in held if r.check == "Dirty limits").said
    back = "puts back vm.dirty_ratio 40" if record else "sets the kernel's defaults"
    assert f"{dirty.FIX} --no-dirty-limits removes them and {back}" in row
    assert KEPT in dirty.found_line(replace(facts, dirty_limits=True, dirty_held=True))
