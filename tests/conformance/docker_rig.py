import fcntl
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from hostbox.cli.template import build
from hostbox.runtime.docker import DockerRuntime

INSTALLED = ("etc/hostbox", "var/lib/hostbox", "opt/hostbox")


def refuse_an_install(items, root: Path = Path("/")) -> None:
    """A test on the engine would change a hostbox installed beside it: it lists the
    templates a test builds, its holders outlive a test's teardown, and a `hostbox up`
    from this checkout as root finds its folders and takes its lock."""
    docker = any(m.name == "docker" for item in items for m in item.iter_markers())
    left = next((path for path in INSTALLED if (root / path).exists()), None)
    if docker and left:
        raise pytest.UsageError(
            f"/{left} exists, so hostbox is installed here, and the docker tests would "
            "change it: run them on a host with no hostbox, as CI's docker job does, "
            "or after sudo hostbox host uninstall --purge"
        )


class DockerUnderTest(DockerRuntime):
    def lose_every_instance(self):
        found = f"docker ps -aq --filter label=hostbox.install={self.install_id}"
        subprocess.run(f"{found} | xargs -r docker rm -f", shell=True, check=True)


def made_template(dockerfile: Path, made: list[str]) -> tuple[str, str]:
    """A template built from `dockerfile`, its id kept in `made` for `untagged`."""
    made.append(f"contract-{uuid4().hex[:12]}")
    return made[-1], build(made[-1], dockerfile=dockerfile)


def untagged(made: list[str]) -> None:
    for template_id in made:
        tag = f"hostbox-template-{template_id}"
        listed = ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", tag]
        tags = subprocess.run(listed, check=True, capture_output=True, text=True)
        rmi = ["docker", "rmi", "--no-prune", *tags.stdout.split()]
        if tags.stdout.split():  # a template the build refused has none
            subprocess.run(rmi, check=True, capture_output=True)


class DockerRun:
    guest_write_seconds = 10

    def __init__(self):
        self.run = uuid4().hex
        self.install_ids = {}
        self.templates = []

    def __call__(self, name="ours"):
        install_id = self.install_ids.setdefault(name, f"{name}-{self.run}")
        return DockerUnderTest(install_id)

    def template(self, dockerfile: Path) -> tuple[str, str]:
        return made_template(dockerfile, self.templates)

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
        untagged(self.templates)


@pytest.fixture
def docker_runtimes():
    run = DockerRun()
    with (Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not hasattr(DockerRuntime, "digest"):
            DockerRuntime.digest = build("base")
        yield run
        run.clean()
