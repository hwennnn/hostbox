import os
import sys
import threading
import time
from dataclasses import replace

import pytest

from hostbox.host import mac
from hostbox.host.box import Box, Failed, strict
from hostbox.host.install import packages
from hostbox.host.plan import SharedKernel
from hostbox.host.steps import Steps
from tests.host.install_fakes import FACTS, Machine

DOCKER = SharedKernel("", "")


def waited(said, wanted, seconds=0.2):
    """What `said` gave until it gave `wanted`, polling for at most `seconds`."""
    heard, deadline = "", time.monotonic() + seconds
    while wanted not in heard and time.monotonic() < deadline:
        time.sleep(0.005)
        heard += said()
    return heard


def test_no_package_step_when_every_package_is_installed(tmp_path, capsys):
    machine = Machine(tmp_path)
    packages(Box(ready=lambda: None, root=tmp_path, run=machine), FACTS, DOCKER)
    assert not [call for call in machine.calls if call[0] in ("apt-get", "dnf")]
    assert "package" not in capsys.readouterr().err


def test_the_missing_packages_are_named_before_the_package_lists(tmp_path, capsys):
    machine = Machine(tmp_path)

    def run(argv):
        if tuple(argv) in (("nft", "--version"), ("docker", "--version")):
            raise Failed("not found")
        return machine(argv)

    box = Box(ready=lambda: None, root=tmp_path, run=run)
    packages(box, replace(FACTS, docker_version="", docker_engine=False), DOCKER)
    said = capsys.readouterr().err.splitlines()
    assert said[0] == "hostbox: not installed: docker.io, nftables"
    assert said[1:3] == [
        "hostbox: fetching the package lists ...",
        "hostbox: installing docker.io, nftables ...",
    ]
    installs = [call for call in machine.calls if call[0] == "apt-get"]
    assert installs == [
        ("apt-get", "update"),
        ("apt-get", "install", "-y", "--no-remove", "docker.io", "nftables"),
    ]  # fmt: skip
    assert box.steps.took.keys() >= {"fetching the package lists", "starting Docker"}


def test_a_silent_step_says_still_after_30_seconds_and_every_30_after(capsys):
    now, err = [100.0], lambda: capsys.readouterr().err
    steps = Steps(clock=lambda: now[0], tick=0.005)
    with steps("loading the base image"):
        for silent, heard, still in ((129, None, 30), (179, 150, 80)):
            if heard:
                now[0] = heard
                steps.heard()
            now[0] = silent
            time.sleep(0.05)
            assert "still" not in err()
            now[0] = silent + 1.0
            line = f"hostbox: still loading the base image, {still} s so far\n"
            assert waited(err, "still") == line
        now[0] = 185.0
    assert err() == "hostbox: loading the base image took 85 s\n"


def test_the_table_is_the_slowest_steps_first_and_eight_at_most():
    steps = Steps()
    for second, name in enumerate("abcdefghij"):
        steps.record(f"step {name}", second)
    steps.record("step a", 20)
    lines = steps.table()
    assert lines[0] == "Where the time went:"
    assert lines[1:4] == ["  step a  20 s", "  step j   9 s", "  step i   8 s"]
    assert len(lines) == 9
    assert Steps().table() == []


@pytest.fixture
def lima_on_path(tmp_path, monkeypatch):
    """A limactl that writes one line, then waits for the test to let it go."""
    go = tmp_path / "go"
    script = tmp_path / "limactl"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        "err = sys.stderr\n"
        "print('hostbox: fetching the package lists ...', file=err, flush=True)\n"
        f"while not os.path.exists({str(go)!r}): time.sleep(0.005)\n"
        "print('hostbox: fetching the package lists took 41 s', file=err)\n"
        "print('Self-test passed: a new machine ran uname -a, and is deleted.')\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(mac, "STEPS", Steps())
    return go


def test_the_mac_shows_each_line_from_inside_as_it_comes(lima_on_path, capsys):
    finished = []

    def install():
        argv = (*mac.SHELL, "sudo", "hostbox", "host", "install")
        finished.append(mac.step(mac.HANDOVER[-1], strict, argv, streamed=True))

    inside = threading.Thread(target=install, daemon=True)
    inside.start()
    try:
        said = waited(lambda: capsys.readouterr().err, "package lists ...", 2)
        assert "hostbox: fetching the package lists ...\n" in said
        assert not finished
    finally:
        lima_on_path.touch()
        inside.join(5)
    assert "Self-test passed" in finished[0]
    assert mac.STEPS.took["fetching the package lists"] == 41
    assert mac.STEPS.table()[1].startswith("  fetching the package lists")


def test_a_failed_step_is_timed_and_a_step_inside_another_is_counted_once(capsys):
    now = [0.0]
    steps = Steps(clock=lambda: now[0], tick=0.005)
    with pytest.raises(Failed), steps("installing hostbox in it"):
        now[0] = 80.0
        steps.inside("fetching the package lists", 60)
        raise Failed("no route to the mirror")
    assert steps.took == {
        "installing hostbox in it": 20,
        "fetching the package lists": 60,
    }
    assert "installing hostbox in it took 80 s" in capsys.readouterr().err
