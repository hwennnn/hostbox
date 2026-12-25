import os
import shutil
import stat
import tarfile
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from docker_rig import docker_runtimes, refuse_an_install
from firecracker_rig import firecracker_runtimes, firecracker_template, proxy_python

from hostbox import durable
from hostbox.host.release import Release
from hostbox.runtime import docker_socket, uid_claims

__all__ = [
    "docker_runtimes", "firecracker_runtimes", "firecracker_template", "proxy_python",
]  # fmt: skip
BEYOND_PYTHON = ("docker", "isolation", "kvm", "install", "load")
NO = "#!/bin/sh\necho 'a test ran {}: give it a fake of its own' >&2\nexit 127\n"


def marked(item, *names: str) -> bool:
    """Its markers alone: its keywords also hold its folders' names, so every test
    under tests/isolation/ would look marked `isolation`."""
    return any(mark.name in names for mark in item.iter_markers())


@pytest.fixture(autouse=True)
def stand_in_images(monkeypatch):
    """A release's stand-in archive, which is not one, holds the version its manifest
    names on either image store."""
    ids = Release.ids

    def stand_in(self, template_id, whole=False):
        path = self.folder / self.templates[template_id]["file"]
        if path.is_file() and tarfile.is_tarfile(path):
            return ids(self, template_id, whole)
        return (self.templates[template_id]["version"],) * 2

    monkeypatch.setattr(Release, "ids", stand_in)


@pytest.fixture(autouse=True)
def no_host_claims(request, tmp_path, monkeypatch):
    if not marked(request.node, "kvm"):
        monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "no-run-folder" / "uids")


@pytest.fixture
def synced(monkeypatch):
    """Each fsync, of a file or a folder, each syncfs, and each rename, in order."""
    steps, fsync, rename, replace = [], os.fsync, os.rename, os.replace

    def synced(descriptor):
        folder = stat.S_ISDIR(os.fstat(descriptor).st_mode)
        steps.append("fsync folder" if folder else "fsync file")
        fsync(descriptor)

    def renamed(real):
        return lambda *args, **kwargs: steps.append("rename") or real(*args, **kwargs)

    monkeypatch.setattr(os, "fsync", synced)
    monkeypatch.setattr(os, "rename", renamed(rename))
    monkeypatch.setattr(os, "replace", renamed(replace))
    monkeypatch.setattr(durable, "syncfs", lambda _: steps.append("syncfs"))
    return steps


@pytest.fixture
def no_volume_holders(monkeypatch):
    """For a stand-in engine with no image to run a holder on."""
    held = "hostbox.runtime.docker.DockerRuntime.hold_volumes"
    monkeypatch.setattr(held, AsyncMock())


@pytest.fixture
def users_written(monkeypatch):
    """Each stand-in guest's process 1 has written its users, as an exec would say."""
    monkeypatch.setattr(
        "hostbox.runtime.docker.DockerRuntime._users_written", AsyncMock()
    )


def reached_the_engine():
    raise AssertionError("an unmarked test reached the Docker engine")


@pytest.fixture(autouse=True)
def no_engine_unless_marked(request, monkeypatch):
    """The gate runs with no Docker socket, so an unmarked test must not need one."""
    if not marked(request.node, *BEYOND_PYTHON):
        monkeypatch.setattr(docker_socket, "find_docker_socket", reached_the_engine)


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    """A run that names no markers and no test leaves out what needs more than
    Python, so a bare run on a shared computer builds nothing on its engine."""
    if config.option.markexpr or any("::" in arg for arg in config.args):
        return refuse_an_install(items)
    beyond = [item for item in items if marked(item, *BEYOND_PYTHON)]
    if beyond:
        config.hook.pytest_deselected(items=beyond)
        items[:] = [item for item in items if item not in beyond]


def pytest_configure(config):
    """No test, or hostbox it starts, finds this user's home, keychain, limactl,
    or launchd."""
    home = Path(tempfile.mkdtemp(prefix="hostbox-tests-home-"))
    config.add_cleanup(lambda: shutil.rmtree(home, ignore_errors=True))
    (home / "bin").mkdir()
    for tool in ("limactl", "launchctl", "caffeinate", "security", "secret-tool"):
        (shim := home / "bin" / tool).write_text(NO.format(tool))
        shim.chmod(0o755)
    os.environ.update(HOME=str(home), PATH=f"{home / 'bin'}:{os.environ['PATH']}")
