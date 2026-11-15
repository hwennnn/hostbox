import os
import shutil
import tempfile
from pathlib import Path

import pytest
from docker_rig import docker_runtimes
from firecracker_rig import firecracker_runtimes, firecracker_template, proxy_python

from hostbox.runtime import docker_socket, uid_claims

__all__ = [
    "docker_runtimes", "firecracker_runtimes", "firecracker_template", "proxy_python",
]  # fmt: skip
BEYOND_PYTHON = ("docker", "isolation", "kvm", "install", "load")
NO_LIMA = "a test ran limactl: give it a fake of its own"


@pytest.fixture(autouse=True)
def no_host_claims(request, tmp_path, monkeypatch):
    if "kvm" not in request.keywords:
        monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "no-run-folder" / "uids")


def reached_the_engine():
    raise AssertionError("an unmarked test reached the Docker engine")


@pytest.fixture(autouse=True)
def no_engine_unless_marked(request, monkeypatch):
    """The gate runs with no Docker socket, so an unmarked test must not need one."""
    if not any(mark in request.keywords for mark in BEYOND_PYTHON):
        monkeypatch.setattr(docker_socket, "find_docker_socket", reached_the_engine)


def pytest_configure(config):
    """No test, or hostbox it starts, finds this user's home or the real limactl."""
    home = Path(tempfile.mkdtemp(prefix="hostbox-tests-home-"))
    config.add_cleanup(lambda: shutil.rmtree(home, ignore_errors=True))
    (shim := home / "bin" / "limactl").parent.mkdir()
    shim.write_text(f"#!/bin/sh\necho '{NO_LIMA}' >&2\nexit 127\n")
    shim.chmod(0o755)
    os.environ.update(HOME=str(home), PATH=f"{shim.parent}:{os.environ['PATH']}")
