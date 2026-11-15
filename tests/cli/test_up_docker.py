import fcntl
import json
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest
from cli_rig import Rig
from test_port import served

from hostbox.cli.template import build
from hostbox.client.client import Client
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.store.store import Store

pytestmark = pytest.mark.docker


def docker(*argv):
    done = subprocess.run(["docker", *argv], check=True, capture_output=True, text=True)
    return done.stdout.split()


def left(install_id):
    labelled = f"label=hostbox.install={install_id}"
    containers = docker("ps", "-aq", "--filter", labelled)
    return containers, docker("volume", "ls", "-q", "--filter", labelled)


@pytest.fixture
def rig(tmp_path):
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        image = build("base")
        rig = Rig(tmp_path, DOCKER_SOCKET=find_docker_socket())
        rig.up("--runtime", "docker")
        rig.image = image
        rig.install_id = Store(tmp_path / ".hostbox/hostbox.sqlite3").meta.install_id
        yield rig
        rig.stop()
        containers, volumes = left(rig.install_id)
        if containers:
            docker("rm", "-f", *containers)
        if volumes:
            docker("volume", "rm", *volumes)


def test_up_on_docker_runs_a_real_machine_and_leaves_nothing(rig):
    host = json.loads(rig("status", "--json").stdout)["host"]
    assert host["runtime"]["kind"] == "docker"
    assert host["runtime"]["version"]
    assert host["isolation"]["statement"].startswith("Isolation: shared kernel.")
    token = (rig.home / ".hostbox/token").read_text()
    templates = Client(rig.url, token).request("GET", "/v1/templates")["templates"]
    assert {x["id"]: x["digest"] for x in templates}["base"] == rig.image

    made = rig("create", "--name", "t", "--json")
    assert made.returncode == 0, made.stderr
    machine = json.loads(rig("get", "t", "--json").stdout)
    assert machine["state"] == "running"
    (container,) = docker(
        "ps", "-q", "--filter", f"label=hostbox.install={rig.install_id}"
    )
    assert docker("inspect", "--format", "{{.Image}}", container) == [rig.image]

    gone = rig("rm", "t", "--yes")
    assert gone.returncode == 0, gone.stderr
    assert left(rig.install_id) == ([], [])


def test_a_job_on_docker_reports_its_code_and_its_output(rig):
    assert rig("create", "--name", "t").returncode == 0
    line = "pwd; echo $A; exit 3"
    said = rig("jobs", "start", "t", "--cwd", "/tmp", "--env", "A=b", "--", line)
    job = said.stdout.split()[0]
    assert rig("jobs", "wait", "t", job).returncode == 3
    said = rig("jobs", "logs", "t", job, "-f")
    assert (said.returncode, said.stdout) == (3, "/tmp\nb\n")


def test_a_real_guest_cannot_drive_a_terminal(rig):
    assert rig("create", "--name", "t").returncode == 0
    made = rig("exec", "t", "--", r'''touch "$(printf 'a\033[2Jb')"''')
    assert made.returncode == 0, made.stderr
    for said in (rig("files", "t").stdout, rig.on_tty("files", "t")):
        assert "/data/home/a\ufffd[2Jb" in said
        assert "\x1b" not in said
    line = r"printf 'a\033[2J\tb\rc\n'"
    assert rig.piped("exec", "t", "--", line) == b"a\x1b[2J\tb\rc\n"
    assert rig.on_tty("exec", "t", "--", line) == "a\ufffd[2J\tb\ufffdc\n"
    assert rig.on_tty("exec", "t", "--raw", "--", line) == "a\x1b[2J\tb\rc\n"


def test_a_job_outlives_a_killed_hostboxd(rig):
    assert rig("create", "--name", "t").returncode == 0
    job = rig("jobs", "start", "t", "--", "sleep 300").stdout.split()[0]
    rig.process.kill()
    rig.process.wait()
    rig.up("--runtime", "docker")
    assert rig("jobs", "ls", "t").stdout == f"{job} running\n"


def test_a_guest_port_reaches_the_owner_and_the_host_publishes_none(rig):
    assert rig("create", "--name", "t").returncode == 0
    assert "Directory listing for /" in served(rig).text
    (container,) = left(rig.install_id)[0]
    shown = "{{json .HostConfig.PortBindings}}"
    assert docker("inspect", "--format", shown, container) in (["{}"], ["null"])


def test_an_owners_dockerfile_makes_a_template_a_create_accepts(rig, tmp_path):
    name = f"owner-{uuid4().hex[:12]}"
    good, bad, empty = (tmp_path / n / "Dockerfile" for n in ("good", "bad", "empty"))
    for file, step in (
        (good, "echo mine >/etc/mark"),
        (bad, "rm /etc/hostbox/passwd"),
        (empty, "truncate -s 0 /usr/local/bin/hostbox-init"),
    ):
        file.parent.mkdir()
        file.write_text(f"FROM hostbox-template-base:latest\nRUN {step}\n")
    try:
        refused = rig("template", "build", name, "--dockerfile", str(bad))
        assert refused.returncode == 1 and "agent (uid 1000)" in refused.stderr
        refused = rig("template", "build", name, "--dockerfile", str(empty))
        assert refused.returncode == 1 and "not hostbox's own" in refused.stderr
        made = rig("template", "build", name, "--dockerfile", str(good))
        assert made.returncode == 0, made.stderr
        created = rig("create", "--name", "t", "--template", name)
        assert created.returncode == 0, created.stderr
        assert rig("exec", "t", "--", "cat /etc/mark").stdout == "mine\n"
        assert rig("rm", "t", "--yes").returncode == 0
    finally:
        if holders := docker("ps", "-aq", "--filter", f"label=hostbox.hold={name}"):
            docker("rm", "--volumes", *holders)
        shown = ["image", "ls", "--format", "{{.Repository}}:{{.Tag}}"]
        tags = docker(*shown, f"hostbox-template-{name}")
        tags += docker(*shown, f"hostbox-candidate-{name}")
        if tags:
            docker("rmi", *tags)
