import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, release_at

from hostbox.host import install as host
from hostbox.host import probe
from hostbox.host.box import Failed, strict

HOSTBOXD = "unix:///var/run/docker.sock"
CHOSEN_ELSEWHERE = (
    "DOCKER_CONTEXT",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)


@pytest.fixture(params=["DOCKER_HOST", "DOCKER_CONTEXT", "config"])
def elsewhere(request, monkeypatch, tmp_path):
    """A caller whose Docker CLI picks another engine, as each way can pick one."""
    if request.param == "DOCKER_HOST":
        monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/other.sock")
    elif request.param == "DOCKER_CONTEXT":
        monkeypatch.setenv("DOCKER_CONTEXT", "other")
    else:
        (tmp_path / "config.json").write_text(json.dumps({"currentContext": "other"}))
        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    monkeypatch.setenv("DOCKER_TLS_VERIFY", "1")
    monkeypatch.setenv("DOCKER_TLS", "1")
    monkeypatch.setenv("DOCKER_CERT_PATH", str(tmp_path))
    return request.param


@pytest.fixture
def heard(machine, monkeypatch):
    """Every command the host commands' own runner starts, with the environment it
    gives each, answered by the fake host."""
    seen = []

    def run(argv, **given):
        seen.append((tuple(map(str, argv)), given.get("env")))
        try:
            return subprocess.CompletedProcess(argv, 0, machine(argv) or "", "")
        except Failed as why:
            return subprocess.CompletedProcess(argv, 1, "", str(why))

    monkeypatch.setattr("hostbox.host.box.subprocess.run", run)
    return seen


def docker_calls(heard):
    found = [(argv, env) for argv, env in heard if argv[0] == "docker"]
    heard.clear()
    return found


def test_every_docker_call_of_the_host_commands_goes_to_hostboxds_engine(
    elsewhere, box, heard, release, tmp_path
):
    box = replace(box, run=strict)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    steps = {
        "install": lambda: host.install(box, release, FACTS),
        "upgrade": lambda: host.upgrade(box, newer, FACTS),
        "rollback": lambda: host.rollback(box),
        "uninstall": lambda: host.uninstall(box, lambda: None, "host-1"),
        "reinstall": lambda: host.install(box, release, FACTS),
        "purge": lambda: host.uninstall(box, lambda: None, "host-1", True, "host-1"),
    }
    for step, run in steps.items():
        run()
        calls = docker_calls(heard)
        assert calls, f"{step} made no docker call to check"
        for argv, env in calls:
            assert env is not None, f"{step}: {argv} ran with the caller's environment"
            assert env["DOCKER_HOST"] == HOSTBOXD, (step, argv)
            assert not set(CHOSEN_ELSEWHERE) & set(env), (step, argv)
            assert "-H" not in argv and "--context" not in argv, (step, argv)


def test_the_probe_asks_hostboxds_engine_and_the_rest_the_callers(
    elsewhere, heard, monkeypatch
):
    monkeypatch.setattr(probe.sys, "platform", "darwin")  # no install is on a Mac
    probe.command(("docker", "version"))
    assert heard.pop()[1] is None  # so doctor there asks the engine the owner uses
    monkeypatch.setattr(probe.sys, "platform", "linux")
    probe.command(("docker", "version"))
    strict(("systemctl", "is-active", "hostboxd"))
    [(_, docker), (_, other)] = heard
    assert docker["DOCKER_HOST"] == HOSTBOXD
    assert not set(CHOSEN_ELSEWHERE) & set(docker)
    assert other is None


@pytest.mark.docker
@pytest.mark.parametrize("way", ["DOCKER_HOST", "DOCKER_CONTEXT", "config"])
def test_the_runner_reaches_hostboxds_engine_whatever_the_caller_picks(
    way, monkeypatch, tmp_path
):
    if not Path(HOSTBOXD.removeprefix("unix://")).exists():
        pytest.skip(f"no engine at {HOSTBOXD}")
    if way == "DOCKER_HOST":  # a socket path where nothing listens
        monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/nothing.sock")
    elif way == "DOCKER_CONTEXT":
        monkeypatch.setenv("DOCKER_CONTEXT", "hostbox-no-such-context")
    else:
        said = {"currentContext": "hostbox-no-such-context"}
        (tmp_path / "config.json").write_text(json.dumps(said))
        monkeypatch.setenv("DOCKER_CONFIG", str(tmp_path))
    with pytest.raises(subprocess.CalledProcessError):
        subprocess.run(("docker", "version"), check=True, capture_output=True)
    assert strict(("docker", "version", "--format", "{{.Server.Version}}")).strip()
