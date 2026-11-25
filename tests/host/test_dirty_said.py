from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, release_at

from hostbox.host import dirty
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.checks import Verdict, report
from hostbox.host.install import Options
from hostbox.host.units import DIRTY, dirty_file

HOSTS, OURS = (0, 0, 20, 10), (*dirty.SET, 0, 0)
BUSY = replace(
    FACTS, quota_mount=False, data_mounted=False, data_empty=True,
    disk_free_gib=60, containers=("db", "web"), dirty=HOSTS,
)  # fmt: skip
AFTER = replace(BUSY, quota_mount=True, data_mounted=True, data_empty=False)
SYSCTL = "etc/sysctl.d/90-hostbox.conf"
UNDO = ("sysctl", "-w", "vm.dirty_ratio=20", "vm.dirty_background_ratio=10")


class Kernel:
    """The running dirty limits, which sysctl changes as the kernel does: a limit set
    in bytes reads its ratio as 0, and the other way round."""

    def __init__(self, machine, values):
        self.machine, self.vm = machine, machine.root / "proc/sys/vm"
        self.vm.mkdir(parents=True)
        for name, value in zip(DIRTY, values, strict=True):
            (self.vm / name).write_text(f"{value}\n")

    def now(self):
        return tuple(int((self.vm / name).read_text()) for name in DIRTY)

    def write(self, name, value):
        kind = name.rsplit("_", 1)[1]
        (self.vm / name).write_text(f"{value}\n")
        other = {"bytes": "ratio"}.get(kind, "bytes")
        (self.vm / name.replace(kind, other)).write_text("0\n")

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        if argv[:2] == ("sysctl", "-p"):
            for line in Path(argv[2]).read_text().splitlines():
                if line.startswith("vm."):
                    self.write(*line.removeprefix("vm.").split(" = "))
        elif argv[:2] == ("sysctl", "-w"):
            for pair in argv[2:]:
                self.write(*pair.removeprefix("vm.").split("="))
        return self.machine(argv)


def on(box, machine, values=HOSTS):
    kernel = Kernel(machine, values)
    return replace(box, run=kernel), kernel


def uninstalled(box, machine, capsys) -> tuple[str, list]:
    capsys.readouterr()
    host.uninstall(box, lambda: None, "host")
    writes = [call for call in machine.calls if call[:2] == ("sysctl", "-w")]
    return capsys.readouterr().out, writes


def test_the_install_says_what_it_set_and_uninstall_puts_back_what_it_replaced(
    box, machine, release, capsys
):
    box, kernel = on(box, machine)
    done = host.install(box, release, BUSY, Options(dirty_limits=True))
    assert kernel.now() == OURS
    kept = box.at(dirty.FILE).read_text()
    assert dirty.done_line(done.facts, done.changed, kept) == (
        "Set vm.dirty_bytes 64 MiB and vm.dirty_background_bytes 16 MiB for the whole "
        "host, in place of vm.dirty_ratio 20 percent and vm.dirty_background_ratio "
        "10 percent; hostbox host uninstall puts those back."
    )
    again = host.install(box, release, replace(AFTER, dirty=kernel.now()))
    assert dirty.done_line(again.facts, again.changed) == ""
    said, writes = uninstalled(box, machine, capsys)
    assert kernel.now() == HOSTS and writes == [UNDO]
    assert "Put vm.dirty_ratio 20 percent and vm.dirty_background_ratio 10" in said
    assert "for the whole host" in said and "next boot" not in said


def test_uninstall_leaves_values_another_tool_changed_and_says_what_is_there(
    box, machine, release, capsys
):
    box, kernel = on(box, machine)
    host.install(box, release, BUSY, Options(dirty_limits=True))
    kernel.write("dirty_bytes", 32 * 2**20)
    said, writes = uninstalled(box, machine, capsys)
    assert writes == []
    assert "vm.dirty_bytes 32 MiB and vm.dirty_background_bytes 16 MiB" in said
    assert "not the pair hostbox sets, so they stay" in said


@pytest.mark.parametrize(
    ("facts", "options"),
    [(BUSY, None), (BUSY, Options(dirty_limits=False)),
     (replace(FACTS, dirty=OURS), None)],
)  # fmt: skip
def test_uninstall_says_nothing_of_limits_this_install_never_changed(
    box, machine, release, capsys, facts, options
):
    box, kernel = on(box, machine, facts.dirty)
    host.install(box, release, facts, options)
    said, writes = uninstalled(box, machine, capsys)
    assert kernel.now() == facts.dirty and writes == [] and "dirty" not in said


DEFAULTS = (
    "Set the kernel's defaults, vm.dirty_ratio 20 percent and vm.dirty_background_"
    "ratio 10 percent, for the whole host in place of hostbox's dirty limits;"
)


@pytest.mark.parametrize("purge", [False, True])
def test_uninstall_after_a_release_that_recorded_none_sets_the_kernels_defaults(
    box, machine, release, tmp_path, capsys, purge
):
    """The file an older release wrote, kept by an upgrade and written back by its
    rollback: the owner asked for hostbox to go, so its pair goes now, not at boot."""
    own = (0, 0, 40, 15)
    box, kernel = on(box, machine, own)
    host.install(box, release, replace(BUSY, dirty=own), Options(dirty_limits=True))
    sysctl = machine.root / SYSCTL
    sysctl.write_text(sysctl.read_text().replace("# replaced: ", "# was: "))
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, replace(AFTER, dirty=kernel.now()))
    assert host.rollback(box) == "0.1.0" and "replaced" not in sysctl.read_text()
    capsys.readouterr()
    host.uninstall(box, lambda: None, "host", purge, "host")
    said = " ".join(capsys.readouterr().out.split())
    writes = [call for call in machine.calls if call[:2] == ("sysctl", "-w")]
    assert writes == [UNDO] and kernel.now() == dirty.KERNEL
    assert DEFAULTS in said and "next boot" not in said and "unknown" not in said


def test_an_upgrade_and_its_rollback_keep_what_the_first_install_replaced(
    box, machine, release, tmp_path, capsys
):
    box, kernel = on(box, machine)
    host.install(box, release, BUSY, Options(dirty_limits=True))
    sysctl = machine.root / SYSCTL
    first = sysctl.read_text()
    assert dirty.replaced(first) == HOSTS
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    host.upgrade(box, newer, replace(AFTER, dirty=kernel.now()))
    assert sysctl.read_text() == first
    assert host.rollback(box) == "0.1.0" and sysctl.read_text() == first
    assert uninstalled(box, machine, capsys)[1] == [UNDO] and kernel.now() == HOSTS


def test_a_rerun_after_a_partly_applied_file_keeps_the_first_record(
    box, machine, release, capsys
):
    box, kernel = on(box, machine)

    def cut(argv):
        if tuple(argv[:2]) == ("sysctl", "-p"):
            kernel.write("dirty_bytes", dirty.SET[0])
            raise Failed("cut short")
        return kernel(argv)

    with pytest.raises(Failed):
        host.install(replace(box, run=cut), release, BUSY, Options(dirty_limits=True))
    host.install(box, release, replace(AFTER, dirty=kernel.now()))
    assert dirty.replaced((machine.root / SYSCTL).read_text()) == HOSTS
    assert uninstalled(box, machine, capsys)[1] == [UNDO] and kernel.now() == HOSTS
    cut_short = (dirty.SET[0], 0, 0, 10)
    assert dirty.recorded(dirty_file(True, None), cut_short, True) is None
    said = dirty.put_back((writes := []).append, dirty_file(True, HOSTS), cut_short)
    assert writes == [] and "now, not the pair hostbox sets, so they stay" in said


@pytest.mark.parametrize(
    "record",
    [(32 * 2**20, 8 * 2**20, 20, 10), (0, 0, 0, 0), (0, 0, -1, 10), (0, 0, 10, 20),
     (0, 0, 101, 10), (2**100, 2**20, 0, 0), (32 * 2**20, 0, 0, 10)],
)  # fmt: skip
def test_a_record_that_is_not_one_whole_state_is_never_put_back(record):
    calls = []
    said = dirty.put_back(calls.append, dirty_file(True, record), OURS)
    assert calls == [] and dirty.replaced(dirty_file(True, record)) is None
    assert "What they replaced is unknown" in said and "kernel's defaults" in said
    said = dirty.put_back(calls.append, dirty_file(True, record), OURS, asked=True)
    assert calls == [list(UNDO)] and said.startswith(DEFAULTS)


@pytest.mark.parametrize(
    ("text", "running", "holds", "said"),
    [(dirty_file(True, HOSTS), OURS, True, "; they replaced vm.dirty_ratio 20"),
     ("vm.dirty_bytes = 33554432\nvm.dirty_background_bytes = 8388608\n",
      (32 * 2**20, 8 * 2**20, 0, 0), True, "as /etc/sysctl.d/90-hostbox.conf sets"),
     ("vm.dirty_bytes = 33554432\nvm.dirty_background_bytes = 8388608\n", OURS,
      False, "sets, vm.dirty_bytes 32 MiB and vm.dirty_background_bytes 8 MiB, so "
      "another setting changed them: sudo sysctl -p /etc/sysctl.d/90-hostbox.conf"),
     ("vm.dirty_ratio = 20\nvm.dirty_background_ratio = 10\n", OURS, False,
      "not what /etc/sysctl.d/90-hostbox.conf sets"),
     ("vm.dirty_ratio = 20\nvm.dirty_background_ratio = 10\n", HOSTS, True, "as /"),
     ("vm.dirty_bytes = 67108864\nvm.dirty_ratio = 10\n", OURS, False,
      "does not read as one whole setting"),
     (dirty_file(False, HOSTS), OURS, True, "until the next boot"),
     (dirty_file(False, None), HOSTS, True, "hostbox leaves them as they are")],
)  # fmt: skip
def test_doctor_compares_the_running_limits_with_what_the_file_sets(
    text, running, holds, said
):
    facts = replace(FACTS, install_id="x", dirty=running, dirty_file=text)
    found = next(r for r in report(facts).findings if r.check == "Dirty limits")
    assert (found.verdict is Verdict.OK) is holds and said in found.said
    assert "for the whole host" in found.said


def test_an_upgrade_with_no_record_invents_none_from_values_changed_since(
    box, machine, release, capsys
):
    box, kernel = on(box, machine)
    host.install(box, release, BUSY, Options(dirty_limits=True))
    file = box.at(dirty.FILE)
    file.write_text(dirty.RECORD.sub("# an older release", file.read_text()))
    kernel.write("dirty_ratio", 40)
    kernel.write("dirty_background_ratio", 15)
    host.install(box, release, replace(AFTER, dirty=kernel.now()))
    assert dirty.replaced(file.read_text()) is None
    said, writes = uninstalled(box, machine, capsys)
    assert writes == [UNDO] and "as before hostbox" not in said


@pytest.mark.parametrize(
    "record",
    [
        "# replaced: dirty_bytes=0 dirty_background_bytes=0 dirty_ratio=101 "
        "dirty_ratio=40 dirty_background_ratio=15",
        "# replaced: dirty_bytes=0 dirty_background_bytes=0 dirty_ratio=20 "
        "dirty_background_ratio=10\n# replaced: dirty_bytes=0 "
        "dirty_background_bytes=0 dirty_ratio=40 dirty_background_ratio=15",
        "# replaced: dirty_bytes=0 dirty_background_bytes=0 dirty_ratio=20 "
        "dirty_background_ratio=10 more=1",
    ],
)
def test_a_record_said_twice_or_with_more_than_its_four_values_is_no_record(record):
    assert dirty.replaced(record + "\nvm.dirty_bytes = 67108864\n") is None


def test_the_install_promises_to_put_back_only_what_it_recorded(box, machine, release):
    mixed = (32 * 2**20, 0, 0, 10)
    box, kernel = on(box, machine, mixed)
    done = host.install(
        box, release, replace(BUSY, dirty=mixed), Options(dirty_limits=True)
    )
    said = dirty.done_line(done.facts, done.changed, box.at(dirty.FILE).read_text())
    assert "puts those back" not in said and "does not put it back" in said
    assert said.startswith("Set vm.dirty_bytes 64 MiB")


def test_a_put_back_that_fails_part_way_says_so_and_gives_the_whole_command():
    def run(argv):
        raise Failed("sysctl: setting key vm.dirty_background_ratio: Invalid argument")

    said = dirty.put_back(run, dirty_file(True, None), OURS, True)
    assert "stay in force" not in said and "failed part way" in said
    assert "may be part hostbox's" in said
    assert "sudo sysctl -w vm.dirty_ratio=20 vm.dirty_background_ratio=10" in said


@pytest.mark.parametrize("way", ["uninstall", "purge", "rerun"])
def test_an_owners_own_pair_of_the_same_size_is_never_reset(
    box, machine, release, capsys, way
):
    """With hostbox's limits off, its file sets none: the same values running are
    the owner's, whatever asks for hostbox's to go."""
    box, kernel = on(box, machine, HOSTS)
    off = Options(dirty_limits=False)
    host.install(box, release, replace(BUSY, dirty=HOSTS), off)
    assert not dirty.sets((machine.root / SYSCTL).read_text())
    for name, value in zip(DIRTY, OURS, strict=True):  # the owner sets the same
        (kernel.vm / name).write_text(f"{value}\n")
    machine.calls[:] = []
    if way == "rerun":
        text = (machine.root / SYSCTL).read_text()
        host.install(box, release, replace(AFTER, dirty=OURS, dirty_file=text), off)
    else:
        host.uninstall(box, lambda: None, "host", way == "purge", "host")
    assert not [call for call in machine.calls if call[:2] == ("sysctl", "-w")]
    assert kernel.now() == OURS
