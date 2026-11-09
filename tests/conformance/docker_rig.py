import fcntl
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from hostbox.cli.template import build
from hostbox.runtime.docker import DockerRuntime


class DockerUnderTest(DockerRuntime):
    def lose_every_instance(self):
        found = f"docker ps -aq --filter label=hostbox.install={self.install_id}"
        subprocess.run(f"{found} | xargs -r docker rm -f", shell=True, check=True)


class DockerRun:
    guest_write_seconds = 10

    def __init__(self):
        self.run = uuid4().hex
        self.install_ids = {}

    def __call__(self, name="ours"):
        install_id = self.install_ids.setdefault(name, f"{name}-{self.run}")
        return DockerUnderTest(install_id)

    def clean(self):
        """Containers go first: one install's helper can hold another's volume."""
        ids = self.install_ids.values()
        lines = [
            f"docker ps -aq --filter label=hostbox.install={id} "
            "| xargs -r docker rm -f; "
            f"docker ps -aq --filter label=hostbox.helper={id} | xargs -r docker rm -f"
            for id in ids
        ] + [
            f"docker {kind} ls -q --filter label=hostbox.install={id}"
            f" | xargs -r docker {kind} rm"
            for kind in ("volume", "network")
            for id in ids
        ]
        for line in lines:
            subprocess.run(line, shell=True, check=True, capture_output=True)


@pytest.fixture
def docker_runtimes():
    run = DockerRun()
    with (Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not hasattr(DockerRuntime, "digest"):
            DockerRuntime.digest = build("base")
        yield run
        run.clean()
