"""A template whose image declares a volume and a healthcheck, through a real
hostboxd on Docker: the engine makes no volume for any machine's lifecycle."""

import json
import os
import pwd
import subprocess
import uuid

import pytest
from test_docker_desktop_api import Claiming
from test_up_docker import docker, left

from hostbox.cli.template import build
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.store.store import Store

pytestmark = pytest.mark.docker
SPILL = (
    "FROM hostbox-template-base:latest\n"
    "RUN install -d -m 1777 /spill\nVOLUME /spill\n"
    "HEALTHCHECK --interval=1s CMD dd if=/dev/zero of=/spill/hc bs=1M count=8\n"
)
HIDES = "FROM hostbox-template-base:latest\nVOLUME /from/home\n"
FILL = "dd if=/dev/zero of=/spill/f bs=1M count=100; ls -s --block-size=M /spill/f"


def stop(rig, install):
    rig.stop()
    containers, volumes = left(install) if install else ([], [])
    if containers:
        docker("rm", "-f", "-v", *containers)
    if volumes:
        docker("volume", "rm", *volumes)


def test_a_declared_volume_is_a_bounded_tmpfs_and_the_engine_makes_none(tmp_path):
    if not docker("images", "-q", "hostbox-template-base:latest"):
        pytest.skip("no base: hostbox template build base")
    template, file = f"spill{uuid.uuid4().hex[:8]}", tmp_path / "Dockerfile"
    file.write_text(SPILL)
    digest = build(template, dockerfile=file)
    rig = Claiming(tmp_path, DOCKER_SOCKET=find_docker_socket())
    before, install = set(docker("volume", "ls", "-q")), None
    try:
        rig.up("--runtime", "docker")
        install = Store(tmp_path / ".hostbox/hostbox.sqlite3").meta.install_id
        made = rig("create", "--name", "s", "--template", template, "--json")
        assert made.returncode == 0, made.stderr
        container = f"hostbox-{json.loads(made.stdout)['id']}"
        inspect = ["docker", "inspect", container]
        said = json.loads(subprocess.run(inspect, capture_output=True).stdout)[0]
        print(said["Mounts"], said["Config"]["Healthcheck"], said["State"])
        assert [(m["Type"], m["Destination"]) for m in said["Mounts"]] == [
            ("volume", "/data")
        ]
        assert said["Config"]["Healthcheck"]["Test"] == ["NONE"]  # Interval stays
        assert "Health" not in said["State"]
        filled = rig("exec", "s", "--", "sh", "-c", FILL)
        print(filled.stdout, filled.stderr)
        assert "No space left on device" in filled.stderr
        assert filled.stdout.split()[0] == "64M"
        for step in (("stop", "s"), ("snapshot", "save", "s", "--name", "v"),
                     ("start", "s"), ("stop", "s"), ("start", "s")):  # fmt: skip
            assert rig(*step).returncode == 0, step
        assert rig("exec", "s", "--", "ls", "-A", "/spill").stdout == ""
        assert rig("rm", "s", "--yes").returncode == 0
        assert rig("snapshot", "rm", "v", "--yes").returncode == 0
        assert set(docker("volume", "ls", "-q")) - before == set()
    finally:
        stop(rig, install)
        docker("rmi", f"hostbox-template-{template}:latest",
               f"hostbox-template-{template}:{digest[7:19]}")  # fmt: skip


def test_a_snapshot_keeps_what_a_declared_volume_of_another_version_would_hide(
    tmp_path, monkeypatch
):
    """The template's older version, made in 1970, lists before every other."""
    if not docker("images", "-q", "hostbox-template-base:latest"):
        pytest.skip("no base: hostbox template build base")
    template, file = f"hides{uuid.uuid4().hex[:8]}", tmp_path / "Dockerfile"
    file.write_text(HIDES)
    with monkeypatch.context() as buildx:  # it reads the epoch, from the real home
        buildx.setenv("DOCKER_CONFIG", f"{pwd.getpwuid(os.getuid()).pw_dir}/.docker")
        buildx.setenv("SOURCE_DATE_EPOCH", "0")
        versions = [build(template, dockerfile=file)]
    file.write_text(HIDES + "LABEL newer=1\n")
    versions.append(build(template, dockerfile=file))
    rig, install = Claiming(tmp_path, DOCKER_SOCKET=find_docker_socket()), None
    try:
        rig.up("--runtime", "docker")
        install = Store(tmp_path / ".hostbox/hostbox.sqlite3").meta.install_id
        for step in (("create", "--name", "h", "--template", template),
                     ("exec", "h", "--", "sh", "-c", "echo kept > /data/home/x"),
                     ("stop", "h"), ("snapshot", "save", "h", "--name", "v"),
                     ("create", "--name", "c", "--snapshot", "v")):  # fmt: skip
            done = rig(*step)
            assert done.returncode == 0, (step, done.stderr)
        read = rig("exec", "c", "--", "cat", "/data/home/x")
        print(read.stdout, read.stderr)
        assert read.stdout == "kept\n"
        for step in (("rm", "h", "--yes"), ("rm", "c", "--yes"),
                     ("snapshot", "rm", "v", "--yes")):  # fmt: skip
            assert rig(*step).returncode == 0, step
    finally:
        stop(rig, install)
        repo = f"hostbox-template-{template}"
        docker("rmi", f"{repo}:latest", *(f"{repo}:{v[7:19]}" for v in versions))
