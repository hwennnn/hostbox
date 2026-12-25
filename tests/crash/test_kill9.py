import fcntl
import subprocess
import tempfile
from pathlib import Path
from time import monotonic, sleep

import pytest
from kill_rig import KillRig

from hostbox.cli.template import build
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.runtime.fake import COUNTER

QUIET_READS = 6
STEPS = [
    pytest.param(step, when, id=f"{when}-{step}")
    for step in ("ensure_disk", "ensure_instance")
    for when in ("before", "after")
]


def count_lines(client):
    return client.exec("t", {"cmd": "cat /data/count"})["stdout"].count("\n")


def stops_growing(client):
    deadline, seen, quiet = monotonic() + 30, -1, 0
    while monotonic() < deadline and quiet < QUIET_READS:
        lines = count_lines(client)
        quiet = quiet + 1 if lines == seen else 0
        seen = lines
        sleep(0.3)
    return quiet == QUIET_READS


def killed_mid_create_converges(rig, step, when):
    client = rig.start(hold=(step, when)).client
    kept = client.settle(client.create({"name": "kept"}), 60)
    client.exec("kept", {"cmd": "echo here > /data/kept"})

    rig.armed.touch()
    made = client.create({"name": "cut"})
    rig.await_reached()
    rig.kill()

    client = rig.start().client
    cut = client.settle(made, 60)
    assert cut["state"] == "running"
    ids = {kept["id"], cut["id"]}
    assert rig.disks() == ids
    assert rig.instances() == sorted(ids)
    pool = client.pool()
    assert pool["slots"]["held"] == 2
    assert pool["machines"]["running"] == 2
    assert pool["queue"] == {"interactive": 0, "batch": 0, "oldestWaitSeconds": 0}
    assert pool["invariantViolations"] == 0
    assert client.exec("kept", {"cmd": "cat /data/kept"})["stdout"] == "here\n"
    assert client.exec("cut", {"cmd": "uname -a"})["exitCode"] == 0


@pytest.fixture
def fake(tmp_path):
    rig = KillRig(tmp_path, "fake")
    yield rig
    rig.stop()


def docker_ids(*argv):
    found = subprocess.run(argv, check=True, capture_output=True, text=True)
    return found.stdout.split()


@pytest.fixture
def docker(tmp_path):
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        build("base")
        rig = KillRig(tmp_path, "docker", DOCKER_SOCKET=find_docker_socket())
        yield rig
        rig.stop()
        labelled = f"label=hostbox.install={rig.install_id}"
        ps = ("docker", "ps", "-aq", "--filter", labelled)
        if containers := docker_ids(*ps):
            docker_ids("docker", "rm", "-f", *containers)
        volumes = ("docker", "volume", "ls", "-q", "--filter", labelled)
        if found := docker_ids(*volumes):
            docker_ids("docker", "volume", "rm", *found)


@pytest.mark.parametrize(("step", "when"), STEPS)
def test_fake_hostboxd_killed_mid_create_converges(fake, step, when):
    killed_mid_create_converges(fake, step, when)


def command_dies_on_restart(rig):
    client = rig.start().client
    machine = client.settle(client.create({"name": "t"}), 60)
    command = rig.exec_in_the_background("t", COUNTER)
    while not count_lines(client):
        assert command.poll() is None, "the command ended before the kill"
    rig.kill()
    command.wait(30)

    client = rig.start().client
    assert stops_growing(client)
    row = next(r for r in rig.execs(machine["id"]) if r.command == COUNTER)
    assert row.exit_code == 137


def test_fake_command_running_at_the_kill_is_killed_on_restart(fake):
    command_dies_on_restart(fake)


def killed_with_a_command_in_the_image(rig):
    client = rig.start(hold=("suspend_instance", "after")).client
    machine = client.settle(client.create({"name": "t"}), 60)
    command = rig.exec_in_the_background("t", COUNTER)
    while not count_lines(client):
        assert command.poll() is None, "the command ended before the kill"
    rig.armed.touch()
    suspending = client.act("t", "suspend")
    rig.await_reached()
    rig.kill()
    command.wait(30)
    return machine, suspending


def the_counter(rig, machine):
    return next(r for r in rig.execs(machine["id"]) if r.command == COUNTER)


def assert_dead_at_once(rig, client, machine):
    lines = count_lines(client)
    assert lines > 0
    assert [count_lines(client) for _ in range(3)] == [lines] * 3
    assert the_counter(rig, machine).exit_code == 137


def test_fake_command_saved_by_a_suspend_dies_when_it_resumes(fake):
    machine, suspending = killed_with_a_command_in_the_image(fake)
    client = fake.start().client
    assert client.settle(suspending, 60)["state"] == "suspended"
    assert the_counter(fake, machine).exit_code is None

    assert client.settle(client.act("t", "resume"), 60)["state"] == "running"
    assert_dead_at_once(fake, client, machine)


@pytest.mark.parametrize("when", ["before", "after"])
def test_fake_saved_command_dies_when_a_kill_cuts_the_resume(fake, when):
    machine, suspending = killed_with_a_command_in_the_image(fake)
    fake.reached.unlink()
    client = fake.start(hold=("ensure_instance", when)).client
    client.settle(suspending, 60)
    resuming = client.act("t", "resume")
    fake.await_reached()
    fake.kill()

    client = fake.start().client
    assert client.settle(resuming, 60)["state"] == "running"
    assert_dead_at_once(fake, client, machine)


@pytest.mark.docker
@pytest.mark.parametrize(("step", "when"), STEPS)
def test_docker_hostboxd_killed_mid_create_converges(docker, step, when):
    killed_mid_create_converges(docker, step, when)


@pytest.mark.docker
def test_docker_command_running_at_the_kill_is_killed_on_restart(docker):
    command_dies_on_restart(docker)
