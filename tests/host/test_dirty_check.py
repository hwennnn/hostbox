import shutil
import subprocess
import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at
from test_dirty_said import AFTER, BUSY, HOSTS, OURS, UNDO, Kernel

from hostbox.host import dirty
from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.checks import Verdict, report
from hostbox.host.disk import POOL_SERVICE as POOL
from hostbox.host.install import Options

PLAIN = replace(FACTS, quota_mount=False, data_mounted=False, data_empty=True)
HELD, KILLED = "success\n", "oom-kill\n"
LIMITS = "vm.dirty_bytes = 67108864\nvm.dirty_background_bytes = 16777216\n"
ASKED = Options(measure_dirty_limits=True)
PAIR = ("sysctl", "-w", "vm.dirty_bytes=67108864", "vm.dirty_background_bytes=16777216")


class Measured(Kernel):
    """A kernel whose check says `answer`, noting the values it ran under."""

    def __call__(self, argv):
        if tuple(argv[:2]) == ("sh", "-c") and "systemd-run" in argv[2]:
            self.machine.calls.append(tuple(map(str, argv)))
            self.under.append(self.now())
            return self.answer
        return super().__call__(argv)


def measured(box, machine, answer, values=HOSTS):
    kernel = Measured(machine, values)
    kernel.answer, kernel.under = answer, []
    return replace(box, run=kernel), kernel


def config(machine) -> dict:
    text = (machine.root / "etc/hostbox/config.toml").read_text()
    return tomllib.loads(text)["pool"]


def test_an_empty_host_whose_kernel_holds_the_write_keeps_its_own_limits(
    box, machine, release, capsys
):
    box, kernel = measured(box, machine, HELD)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))
    assert kernel.under == [HOSTS] and kernel.now() == HOSTS
    assert "vm." not in box.at(dirty.FILE).read_text()
    assert (pool := config(machine))["dirty_limits"] is False and pool["writes_held"]
    said = "a buffered write of 128 MiB in a cgroup of 32 MiB, at 50 MiB/s through "
    assert said + "fsync, finished, so this kernel holds" in capsys.readouterr().err


def test_a_busy_host_whose_kernel_kills_the_writer_gets_the_pair(
    box, machine, release, capsys
):
    box, kernel = measured(box, machine, KILLED)
    heard = []
    host.install(box, release, BUSY, None, lambda lines: heard.extend(lines) or True)
    assert kernel.now() == OURS and config(machine)["writes_held"] is False
    assert "got its writer killed" in capsys.readouterr().err


def test_nothing_is_measured_before_the_owner_confirms(box, machine, release):
    (box, kernel), heard = measured(box, machine, KILLED), []
    with pytest.raises(host.Refused, match="nothing is changed"):
        host.install(box, release, BUSY, None, heard.extend)
    assert kernel.under == [] and not [c for c in machine.calls if "systemd-run" in c]
    assert "Once you confirm, measures, by a buffered write of" in "\n".join(heard)


@pytest.mark.parametrize(("free", "runs"), [(1152 * 2**20 - 1, 0), (1152 * 2**20, 1)])
def test_the_check_needs_room(box, machine, release, monkeypatch, capsys, free, runs):
    asked, usage = [], shutil._ntuple_diskusage(2**40, 2**40 - free, free)
    monkeypatch.setattr(shutil, "disk_usage", lambda at: asked.append(str(at)) or usage)
    box, kernel = measured(box, machine, HELD, HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))
    assert len(kernel.under) == runs and asked == [f"{machine.root}/var/lib/hostbox"]
    assert ("too little room to measure" in capsys.readouterr().err) is not runs


def test_a_run_that_finds_the_pair_never_lifts_it_and_doctor_names_the_measure(
    box, machine, release, tmp_path, capsys
):
    box, kernel = measured(box, machine, "timeout\n", HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))  # unknown: the old rule
    assert kernel.now() == OURS and "writes_held" not in config(machine)
    kernel.answer, machine.calls[:] = HELD, []
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    text = box.at(dirty.FILE).read_text()
    host.upgrade(box, newer, replace(AFTER, dirty=OURS, dirty_file=text))
    host.install(box, newer, replace(AFTER, dirty=OURS, dirty_file=text))
    assert kernel.under == [HOSTS] and kernel.now() == OURS
    assert not [call for call in machine.calls if call[:2] == ("sysctl", "-w")]
    assert text.endswith(LIMITS) and "writes_held" not in config(machine)
    assert "--measure-dirty-limits" in capsys.readouterr().err
    facts = replace(FACTS, install_id="x", dirty=OURS, dirty_file=text)
    found = next(r for r in report(facts).findings if r.check == "Dirty limits")
    assert found.verdict is Verdict.OK and "not measured" in found.said
    assert f"{dirty.FIX} --measure-dirty-limits measures it" in found.said


@pytest.mark.parametrize(
    ("answer", "after", "held"), [(HELD, HOSTS, True), (KILLED, OURS, False)]
)
def test_the_measure_asked_for_restores_the_pair_from_outside_the_installer(
    box, machine, release, answer, after, held
):
    box, kernel = measured(box, machine, "", HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))
    kernel.answer, machine.calls[:] = answer, []
    host.install(box, release, replace(AFTER, dirty=OURS), ASKED)
    assert kernel.under == [HOSTS, HOSTS] and kernel.now() == after
    assert config(machine)["writes_held"] is held
    order = [c for c in machine.calls if c[0] in ("systemd-run", "sysctl", "sh")]
    guard, lift, check, back = order[:4]
    assert {"--on-active=60", "--timer-property=AccuracySec=1s", *PAIR} <= set(guard)
    assert lift == UNDO and check[:2] == ("sh", "-c") and back == PAIR
    stop = ("systemctl", "stop", f"{dirty.GUARD}.timer")
    assert machine.calls.index(stop) > machine.calls.index(back)


def test_an_unknown_is_never_recorded_and_is_measured_again(box, machine, release):
    box, kernel = measured(box, machine, "timeout\n")
    host.install(box, release, BUSY)
    assert kernel.now() == HOSTS and "writes_held" not in config(machine)
    kernel.answer = HELD
    host.install(box, release, replace(AFTER, dirty=HOSTS))
    assert kernel.under == [HOSTS, HOSTS] and config(machine)["writes_held"] is True


def test_a_rerun_that_turns_them_off_puts_back_what_was_recorded(
    box, machine, release, capsys
):
    box, kernel = measured(box, machine, "", HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))
    assert kernel.now() == OURS
    off = Options(dirty_limits=False)
    done = host.install(box, release, replace(AFTER, dirty=OURS), off)
    assert kernel.now() == HOSTS == done.facts.dirty
    assert "vm." not in box.at(dirty.FILE).read_text()
    assert "Put vm.dirty_ratio 20 percent and" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("held", "holds", "said"),
    [(True, True, "hostbox leaves them as they are, since a buffered write"),
     (False, False, "got its writer killed: sudo hostbox host install --from "
      "RELEASE --dirty-limits sets them"),
     (None, True, "hostbox leaves them as they are")],
)  # fmt: skip
def test_doctor_says_what_the_install_measured(held, holds, said):
    facts = replace(FACTS, install_id="x", dirty=HOSTS, dirty_held=held)
    found = next(r for r in report(facts).findings if r.check == "Dirty limits")
    assert (found.verdict is Verdict.OK) is holds and said in found.said


@pytest.mark.parametrize(
    ("out", "held"),
    [(HELD, True), (KILLED, False), ("timeout\n", None), ("exit-code\n", None),
     ("signal\n", None), ("137\n", None), ("", None)],
)  # fmt: skip
def test_only_the_cgroups_own_kill_reads_as_killed(box, machine, out, held):
    box, kernel = measured(box, machine, out)
    assert dirty.measure(box, HOSTS, "", "/")[0] is held


def test_a_measure_that_does_not_finish_changes_nothing(box, machine, release, capsys):
    box, kernel = measured(box, machine, HELD, HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS), Options(dirty_limits=True))
    text, kept = box.at(dirty.FILE).read_text(), config(machine)
    facts = replace(AFTER, dirty=OURS, dirty_held=True, dirty_file=text)

    def refused(argv):  # as when the timer of a run killed under a minute ago runs
        if argv[0] == "systemd-run":
            raise Failed("Unit hostbox-dirty-restore.timer already exists")
        return kernel(argv)

    kernel.answer = "timeout\n"
    host.install(box, release, facts, ASKED)
    host.install(replace(box, run=refused), release, facts, ASKED)
    assert kernel.under == [HOSTS, HOSTS] and kernel.now() == OURS
    assert box.at(dirty.FILE).read_text() == text and config(machine) == kept
    said = capsys.readouterr().err
    assert "in timeout, so it decides nothing" in said and "no timer could be" in said


def test_the_check_file_is_the_units_own_and_removed_by_it(tmp_path):
    bin_, folder = tmp_path, tmp_path / "pool"
    for name, body in {"timeout": 'shift; exec "$@"', "systemd-run": 'printf "%s\\n" '
                       '"$@" >"$0.args"; echo "Finished with result: success"'}.items():
        (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_ / name).chmod(0o755)
    folder.mkdir()
    env, argv = {"PATH": f"{bin_}:/usr/bin:/bin"}, (str(folder), "abcd1234")
    run = subprocess.run(("sh", "-c", dirty.CHECK, "sh", *argv), env=env, text=True,
                         capture_output=True, check=True)  # fmt: skip
    assert run.stdout == "success\n" and not list(folder.iterdir())
    args = (bin_ / "systemd-run.args").read_text().splitlines()
    path = f"{folder}/.hostbox-dirty-check-abcd1234"
    assert {path, f"ExecStopPost=rm -f {path}", "RuntimeMaxSec=30"} <= {*args}
    inside = "\n".join(args)  # the unit writes only under limits it has read back
    assert inside.index("wbps=52428800") < inside.index("|| exit 3") < inside.index(
        'exec dd if=/dev/urandom of="$0"'
    ) and 'grep -qx 33554432 "$g/memory.max"' in inside
    assert {"--wait", "--collect", "--unit=hostbox-dirty-check-abcd1234"} <= {*args}


def test_the_pair_is_read_from_the_kernel_and_no_write_under_it_decides(
    box, machine, release, capsys
):
    box, kernel = measured(box, machine, "", HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))
    box.at(dirty.FILE).unlink()
    kernel.answer, facts = HELD, replace(AFTER, dirty=OURS, dirty_file="")
    kernel.write = lambda name, value: None  # another tool holds the pair
    host.install(box, release, facts, ASKED)
    del kernel.write
    assert kernel.under == [HOSTS] and "writes_held" not in config(machine)
    assert "under hostbox's dirty limits" in capsys.readouterr().err
    host.install(box, release, facts, ASKED)
    assert kernel.under == [HOSTS, HOSTS] and config(machine)["writes_held"] is True
    assert "records nothing they replaced" in capsys.readouterr().err


@pytest.mark.parametrize("options", [Options(dirty_limits=False), ASKED])
def test_the_flags_do_the_same_when_the_release_given_is_newer(
    box, machine, release, tmp_path, options
):
    box, kernel = measured(box, machine, "", HOSTS)
    host.install(box, release, replace(PLAIN, dirty=HOSTS))
    assert kernel.now() == OURS
    kernel.answer, kernel.under = HELD, []
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb")
    text = box.at(dirty.FILE).read_text()
    facts = replace(AFTER, dirty=OURS, dirty_file=text)
    host.install(box, newer, facts, options)
    assert kernel.now() == HOSTS and config(machine)["dirty_limits"] is False
    assert "vm." not in box.at(dirty.FILE).read_text()
    assert kernel.under == ([HOSTS] if options is ASKED else [])


@pytest.mark.parametrize("newer", [False, True])
def test_an_unmounted_pool_is_mounted_first(box, machine, release, tmp_path, newer):
    box, kernel = measured(box, machine, HELD, HOSTS)
    host.install(box, release, BUSY, Options(dirty_limits=False))
    box.at(host.DATA).rename(tmp_path / "pool")  # the pool's files, not mounted
    box.at(host.DATA).mkdir(mode=0o700)

    def mounts(argv):
        if tuple(argv) == ("systemctl", "enable", "--now", POOL):
            box.at(host.DATA).rmdir()
            (tmp_path / "pool").rename(box.at(host.DATA))
        return kernel(argv)

    given = release_at(tmp_path / "new", "0.2.0", "bbbbbbbbbbbb") if newer else release
    unmounted = replace(AFTER, quota_mount=False, data_mounted=False, data_empty=True)
    machine.calls[:] = []
    host.install(replace(box, run=mounts), given, unmounted, ASKED)
    check = next(i for i, call in enumerate(machine.calls) if call[:2] == ("sh", "-c"))
    assert machine.calls.index(("systemctl", "enable", "--now", POOL)) < check


@pytest.mark.parametrize("ends", [KILLED, "timeout\n", "", Failed("sh: killed")])
def test_the_installer_removes_the_file_however_the_writer_ends(box, machine, ends):
    folder, kernel = box.at("/pool"), Kernel(machine, HOSTS)
    folder.mkdir()
    (beside := folder / ".hostbox-dirty-check-0000beef").write_text("another's")

    def writes(argv):  # a writer killed with 31 MB written, its ExecStopPost not run
        if tuple(argv[:2]) != ("sh", "-c"):
            return kernel(argv)
        (folder / f".hostbox-dirty-check-{argv[5]}").write_bytes(bytes(31 << 20))
        if isinstance(ends, Exception):
            raise ends
        return ends

    dirty.measure(replace(box, run=writes), HOSTS, "", "/pool")
    assert list(folder.iterdir()) == [beside] and beside.read_text() == "another's"


EXCL_DD = """for a; do case $a in of=*) o=${a#of=};; conv=excl*) x=1;; esac; done
[ "$x" ] && { [ -e "$o" ] || [ -L "$o" ]; } && exit 1  # as O_CREAT|O_EXCL refuses
printf written >"$o"
"""
UNIT = """echo "$@" >>"$0.args"
while [ "$1" != sh ]; do shift; done
"$@" && r=success || r=exit-code; echo "Finished with result: $r"
"""


def test_the_unit_makes_the_file_afresh_and_never_writes_through_a_name(tmp_path):
    bin_, folder = tmp_path / "bin", tmp_path / "pool"
    bin_.mkdir(), folder.mkdir()
    stand_ins = {"timeout": 'shift; exec "$@"', "grep": "exit 0", "cut": "echo /x"}
    for name, body in {**stand_ins, "dd": EXCL_DD, "systemd-run": UNIT}.items():
        (bin_ / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_ / name).chmod(0o755)
    (victim := tmp_path / "victim").write_text("kept")
    (folder / ".hostbox-dirty-check-feed0001").symlink_to(victim)
    env = {"PATH": f"{bin_}:/usr/bin:/bin"}
    for token, result in (("feed0001", "exit-code\n"), ("feed0002", "success\n")):
        argv = ("sh", "-c", dirty.CHECK, "sh", str(folder), token)
        run = subprocess.run(argv, env=env, text=True, capture_output=True, check=True)
        assert run.stdout == result and victim.read_text() == "kept"
    assert "UMask=0077" in (bin_ / "systemd-run.args").read_text()


def test_a_name_already_there_is_neither_written_nor_removed(box, machine, monkeypatch):
    folder, kernel = box.at("/pool"), Kernel(machine, HOSTS)
    folder.mkdir()
    monkeypatch.setattr(dirty.secrets, "token_hex", lambda _: "1234abcd")
    (there := folder / ".hostbox-dirty-check-1234abcd").write_text("existing")
    held, said = dirty.measure(replace(box, run=kernel), HOSTS, "", "/pool")
    assert held is None and "is there already" in said
    assert there.read_text() == "existing"
    assert not [call for call in machine.calls if tuple(call[:2]) == ("sh", "-c")]
