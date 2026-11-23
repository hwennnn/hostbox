import os
import stat
from contextlib import contextmanager
from dataclasses import replace as changed
from pathlib import Path

import pytest
from install_fakes import FACTS, release_at, tree

from hostbox.host import install as host
from hostbox.host.box import Failed
from hostbox.host.own import SETTINGS

WRITES_ON_A_NEW_HOST = 9
WRITES_IN_A_REPAIR = len(SETTINGS) + 1
RELOAD, LIMITS = "systemctl daemon-reload", "systemctl set-property"
DIRTY, RESTART, READY = "sysctl -p", "systemctl restart hostboxd", "ready"
EXPOSE = host.Options(expose=True)


class Killed(BaseException):
    pass


@pytest.fixture
def killed_in_write(monkeypatch):
    """Dies in put() on its nth write, with half the file written or all of it.

    Moving the symlink is not counted: it has no half to leave.
    """
    replace = Path.replace

    @contextmanager
    def dying(n, landed=False):
        count = iter(range(n - 1, -1, -1))

        def replacing(path, target):
            if path.is_symlink() or not path.name.endswith(".new"):
                return replace(path, target)
            if next(count) != 0:
                return replace(path, target)
            if landed:
                replace(path, target)
            else:
                os.truncate(path, path.stat().st_size // 2)
            raise Killed(path)

        with monkeypatch.context() as patch:
            patch.setattr(Path, "replace", replacing)
            with pytest.raises(Killed):
                yield

    return dying


def temporaries(root):
    return list(root.rglob(".*.new"))


def spoil(box):
    for name in SETTINGS:
        with box.at(name).open("a") as file:
            file.write("# changed\n")


def ran(machine, *commands):
    said = [" ".join(call) for call in machine.calls]
    return [c for c in commands if not any(s.startswith(c) for s in said)] == []


def settled(box, machine, release):
    machine.calls = []
    assert host.install(box, release, FACTS).changed == ()
    assert machine.changing() == [] and temporaries(machine.root) == []


def recovers(box, machine, release, *commands):
    machine.calls = []
    done = host.install(box, release, FACTS)
    assert ran(machine, *commands)
    calls = machine.calls
    settled(box, machine, release)
    return done, calls


def dying_at(box, command, death):
    def run(argv):
        if " ".join(map(str, argv)).startswith(command):
            raise death(command)
        return box.run(argv)

    return changed(box, run=run, ready=lambda: run((READY,)))


@pytest.mark.parametrize("n", range(1, WRITES_ON_A_NEW_HOST + 1))
def test_a_rerun_finishes_an_install_killed_in_a_write(
    box, machine, release, killed_in_write, n
):
    with killed_in_write(n):
        host.install(box, release, FACTS)
    assert len(temporaries(machine.root)) == 1
    host.install(box, release, FACTS)
    assert temporaries(machine.root) == [] and machine.running
    assert (machine.root / "etc/hostbox/token").read_text().startswith("hbo_")
    done = tree(machine.root)
    host.install(box, release, FACTS)
    assert tree(machine.root) == done


@pytest.mark.parametrize("n", range(1, WRITES_ON_A_NEW_HOST + 1))
@pytest.mark.parametrize("landed", [False, True])
def test_a_rerun_applies_what_a_killed_install_never_did(
    box, machine, release, killed_in_write, n, landed
):
    with killed_in_write(n, landed):
        host.install(box, release, FACTS)
    assert not ran(machine, DIRTY)
    host.install(box, release, FACTS)
    assert ran(machine, RELOAD, LIMITS, DIRTY) and machine.running
    folder = box.at("/etc/hostbox").stat()
    assert (stat.S_IMODE(folder.st_mode), folder.st_gid) == (0o750, os.getegid())
    settled(box, machine, release)


@pytest.mark.parametrize("n", range(2, WRITES_IN_A_REPAIR + 1))
@pytest.mark.parametrize("landed", [False, True])
def test_a_rerun_applies_a_killed_repair_to_a_running_hostboxd(
    box, machine, release, killed_in_write, n, landed
):
    host.install(box, release, FACTS)
    spoil(box)
    with killed_in_write(n, landed):
        host.install(box, release, FACTS)
    done, _ = recovers(box, machine, release, RELOAD, LIMITS, DIRTY, RESTART)
    assert set(done.changed) == set(SETTINGS)


@pytest.mark.parametrize("command", [RELOAD, LIMITS, DIRTY, RESTART, READY])
@pytest.mark.parametrize("death", [Killed, Failed])
def test_a_rerun_applies_all_of_an_apply_that_stopped(
    box, machine, release, command, death
):
    host.install(box, release, FACTS)
    spoil(box)
    with pytest.raises(death):
        host.install(dying_at(box, command, death), release, FACTS)
    recovers(box, machine, release, RELOAD, LIMITS, DIRTY, RESTART)


def test_a_rerun_applies_a_killed_resize(box, machine, release, killed_in_write):
    host.install(box, release, FACTS)
    smaller = changed(FACTS, mem_available_mib=6000)
    with killed_in_write(3, landed=True):
        host.resize(box, smaller, lambda old, new: True)
    _, calls = recovers(box, machine, release, RELOAD, LIMITS, RESTART)
    assert any("AllowedCPUs=0-6" in call for call in calls)


def test_a_rerun_restarts_for_an_exposure_killed_before_it(box, machine, release):
    host.install(box, release, FACTS)

    def dying(config):
        with config.open("a") as file:
            file.write('\n[server]\nallowed_hosts = ["box.tail.ts.net"]\n')
        raise Killed

    with pytest.raises(Killed):
        host.install(changed(box, expose=dying), release, FACTS, EXPOSE)
    done, _ = recovers(box, machine, release, RESTART)
    assert done.url == "https://box.tail.ts.net"


def test_an_exposure_that_failed_restarts_nothing(box, machine, release):
    host.install(box, release, FACTS)
    machine.calls = []
    done = host.install(changed(box, expose=lambda _: None), release, FACTS, EXPOSE)
    assert done.changed == () and not ran(machine, RESTART)
    settled(box, machine, release)


@pytest.fixture
def newer(tmp_path):
    return release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")


@pytest.mark.parametrize("n", range(5, 4 + WRITES_IN_A_REPAIR))
@pytest.mark.parametrize("landed", [False, True])
def test_a_rerun_applies_what_a_killed_upgrade_never_did(
    box, machine, release, newer, killed_in_write, n, landed
):
    host.install(box, release, FACTS)
    spoil(box)
    with killed_in_write(n, landed):
        host.upgrade(box, newer, FACTS)
    machine.calls = []
    host.upgrade(box, newer, FACTS)
    assert ran(machine, RELOAD, LIMITS, DIRTY) and machine.running
    settled(box, machine, newer)


def test_a_rollback_applies_what_is_unapplied(
    box, machine, release, newer, killed_in_write
):
    host.install(box, release, FACTS)
    spoil(box)
    spoiled = {name: box.at(name).read_text() for name in SETTINGS}
    with killed_in_write(9, landed=True):
        host.upgrade(box, newer, FACTS)
    machine.calls = []
    host.rollback(box)
    assert ran(machine, RELOAD, LIMITS, DIRTY) and machine.running
    assert {name: box.at(name).read_text() for name in SETTINGS} == spoiled
    recovers(box, machine, release, RELOAD, LIMITS, DIRTY, RESTART)


@pytest.mark.parametrize(
    ("n", "left"),
    [
        (1, ".upgrading.json.new"),
        (2, ".found.json.new"),
        (3, ".bbbbbbbbbbbb.new"),
        (4, "..0.1.0.json.new"),
    ],
)
def test_a_rerun_finishes_an_upgrade_killed_in_a_write(
    box, machine, release, newer, killed_in_write, n, left
):
    host.install(box, release, FACTS)
    with killed_in_write(n):
        host.upgrade(box, newer, FACTS)
    assert [path.name for path in temporaries(machine.root)] == [left]
    host.upgrade(box, newer, FACTS)
    assert temporaries(machine.root) == []
    assert host.installed_version(box) == "0.2.0"


@pytest.mark.parametrize("n", range(1, WRITES_ON_A_NEW_HOST + 1))
def test_an_uninstall_leaves_no_temporary_file(
    box, machine, release, killed_in_write, n
):
    with killed_in_write(n):
        host.install(box, release, FACTS)
    host.uninstall(box, lambda: None, "host")
    assert temporaries(machine.root) == []
    assert not (machine.root / "var/lib/hostbox/applying.json").exists()


def test_an_uninstall_removes_the_link_a_killed_move_left(box, machine, release):
    host.install(box, release, FACTS)
    left = machine.root / "usr/local/bin/.hostbox.new"
    left.symlink_to(machine.root / "opt/hostbox/0.1.0/bin/hostbox")
    host.uninstall(box, lambda: None, "host")
    assert not left.is_symlink() and temporaries(machine.root) == []
