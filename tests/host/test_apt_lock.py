from dataclasses import replace

import pytest

from hostbox.host import apt
from hostbox.host.box import Box, Failed
from hostbox.host.install import packages
from hostbox.host.plan import SharedKernel
from tests.host.install_fakes import FACTS, Machine

DOCKER = SharedKernel("", "")
# What apt-get 2.4 on Ubuntu 22.04 says while Ubuntu's daily upgrade runs.
LISTS = (
    "E: Could not get lock /var/lib/apt/lists/lock. It is held by process 1234 "
    "(unattended-upgr)\nE: Unable to lock directory /var/lib/apt/lists/"
)
FRONTEND = (
    "E: Could not get lock /var/lib/dpkg/lock-frontend. It is held by process 1234 "
    "(unattended-upgr)\nE: Unable to acquire the dpkg frontend lock "
    "(/var/lib/dpkg/lock-frontend), is another process using it?"
)


def locked_for(tmp_path, refusals):
    """A host with no engine, whose apt-get refuses as `refusals` say, in order,
    for each command, before it runs."""
    machine, left = Machine(tmp_path), dict(refusals)

    def run(argv):
        if tuple(argv) == ("docker", "--version"):
            raise Failed("not found")
        said = " ".join(argv)
        if argv[0] == "apt-get" and left.get(argv[1]):
            machine.calls.append(tuple(argv))
            raise Failed(f"{said} failed: {left[argv[1]].pop(0)}")
        return machine(argv)

    return machine, Box(ready=lambda: None, root=tmp_path, run=run)


@pytest.fixture(autouse=True)
def now(monkeypatch):
    """A clock that moves only as apt-get's pauses move it."""
    now = [0.0]
    monkeypatch.setattr(apt, "clock", lambda: now[0])
    monkeypatch.setattr(apt, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    return now


def test_a_held_apt_lock_is_waited_for_then_the_engine_installs(tmp_path, capsys):
    machine, box = locked_for(tmp_path, {"update": [LISTS] * 2, "install": [FRONTEND]})
    packages(box, replace(FACTS, docker_version="", docker_engine=False), DOCKER)
    calls = [call for call in machine.calls if call[0] == "apt-get"]
    assert calls == [("apt-get", "update")] * 3 + [
        ("apt-get", "install", "-y", "--no-remove", "docker.io")
    ] * 2
    said = capsys.readouterr().err
    waiting = (
        "hostbox: process 1234 (unattended-upgr) holds {}, so apt-get waits for it, "
        "for up to 10 minutes\n"
    )
    assert said.count(waiting.format("/var/lib/apt/lists/lock")) == 1
    assert said.count(waiting.format("/var/lib/dpkg/lock-frontend")) == 1
    assert ("systemctl", "enable", "--now", "docker") in machine.calls


def test_a_lock_held_past_the_wait_stops_naming_its_holder(tmp_path, now):
    machine, box = locked_for(tmp_path, {"update": [LISTS] * 200})
    with pytest.raises(Failed) as stopped:
        packages(box, replace(FACTS, docker_version="", docker_engine=False), DOCKER)
    assert str(stopped.value) == (
        "process 1234 (unattended-upgr) held /var/lib/apt/lists/lock for 10 minutes, "
        "so apt-get update could not run: run this again once it ends"
    )
    assert machine.calls.count(("apt-get", "update")) == 121  # every 5 s, 10 minutes
    assert now[0] == 600
    assert not [call for call in machine.calls if call[1:2] == ("install",)]


def test_any_other_apt_failure_stops_at_once(tmp_path):
    missing = "E: Unable to locate package docker.io"
    machine, box = locked_for(tmp_path, {"install": [missing, missing]})
    with pytest.raises(Failed, match="Unable to locate package docker.io"):
        packages(box, replace(FACTS, docker_version="", docker_engine=False), DOCKER)
    install = ("apt-get", "install", "-y", "--no-remove", "docker.io")
    assert machine.calls.count(install) == 1


def test_apt_get_runs_in_the_c_locale_so_its_lock_message_is_read(monkeypatch):
    from hostbox.host.box import environment

    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    assert environment(["apt-get", "update"])["LC_ALL"] == "C"
    assert environment(["ls"]) is None
