import fcntl
import json
import os
import signal
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
from cli_rig import Rig

from hostbox.cli.template import build
from hostbox.runtime.docker import UID, USERS
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.store.store import Store

pytestmark = pytest.mark.docker

LEASE = "/run/hostbox/lease"
WITHIN_SECONDS = 330


def docker(*argv):
    done = subprocess.run(["docker", *argv], check=True, capture_output=True, text=True)
    return done.stdout.strip()


def guest_of(install_id):
    return docker("ps", "-q", "--filter", f"label=hostbox.install={install_id}")


def in_guest(container, user, line):
    labels = docker("inspect", "--format", "{{json .Config.Labels}}", container)
    uid = int(json.loads(labels)[UID]) + USERS[user]
    argv = ["docker", "exec", "-u", f"{uid}:{uid}", container, "bash", "-c", line]
    return subprocess.run(argv, capture_output=True, text=True)


def lease_age(container):
    line = f"echo $(($(date +%s) - $(stat -c %Y {LEASE})))"
    return int(in_guest(container, "init", line).stdout)


def age_lease(container, seconds):
    done = in_guest(container, "init", f"touch -d '{seconds} seconds ago' {LEASE}")
    assert done.returncode == 0, done.stderr


def until_gone(install_id, seconds):
    deadline = time.monotonic() + seconds
    while guest_of(install_id):
        assert time.monotonic() < deadline, f"a guest outlived {seconds} seconds"
        time.sleep(1)


@contextmanager
def frozen(rig):
    """No tick can renew the lease while hostboxd is stopped."""
    rig.process.send_signal(signal.SIGSTOP)
    try:
        yield
    finally:
        rig.process.send_signal(signal.SIGCONT)


@pytest.fixture
def rig(tmp_path):
    """Holds the shared lock only to build and launch: a guest keeps its image."""
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    rig = Rig(tmp_path, DOCKER_SOCKET=find_docker_socket())
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        build("base")
        rig.up("--runtime", "docker")
        made = rig("create", "--name", "t", "--json")
        assert made.returncode == 0, made.stderr
    rig.machine = json.loads(made.stdout)["id"]
    rig.install_id = Store(tmp_path / ".hostbox/hostbox.sqlite3").meta.install_id
    rig.container = guest_of(rig.install_id)
    assert rig.container
    yield rig
    rig.stop()
    label = f"label=hostbox.install={rig.install_id}"
    if found := docker("ps", "-aq", "--filter", label).split():
        docker("rm", "-f", *found)
    if volumes := docker("volume", "ls", "-q", "--filter", label).split():
        docker("volume", "rm", *volumes)


def test_a_tick_renews_the_lease_and_a_guest_cannot(rig):
    age_lease(rig.container, 200)
    assert rig("admin", "reap").returncode == 0
    assert lease_age(rig.container) < 10

    with frozen(rig):
        age_lease(rig.container, 200)
        for line in (f"touch {LEASE}", f"rm -f {LEASE}", "mv /run/hostbox /run/x"):
            assert in_guest(rig.container, "agent", line).returncode != 0, line
        assert lease_age(rig.container) >= 200


def test_a_stale_lease_ends_the_guest_and_a_renewed_one_does_not(rig):
    age_lease(rig.container, 299)
    assert rig("admin", "reap").returncode == 0
    time.sleep(10)
    assert guest_of(rig.install_id) == rig.container

    with frozen(rig):
        age_lease(rig.container, 301)
        until_gone(rig.install_id, 15)
    assert rig("admin", "reap").returncode == 0
    machine = json.loads(rig("get", "t", "--json").stdout)
    assert (machine["state"], machine["lastError"]["code"]) == (
        "stopped", "instance_lost",
    )  # fmt: skip


def test_dead_hostboxd_frees_every_guest_within_330_seconds(rig):
    begun = time.monotonic()
    os.kill(rig.process.pid, signal.SIGKILL)
    rig.process.wait(10)
    until_gone(rig.install_id, WITHIN_SECONDS)
    print(f"guest gone {time.monotonic() - begun:.0f} seconds after the kill")
