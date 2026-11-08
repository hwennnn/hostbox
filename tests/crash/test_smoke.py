import fcntl
import os
import subprocess
import tempfile
from pathlib import Path

import pytest

SMOKE = Path(__file__).parents[2] / "scripts/smoke.sh"


def smoke(*argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
    return subprocess.run(
        [SMOKE, *argv], env=env, capture_output=True, text=True, timeout=500
    )


def test_smoke_passes_on_fake():
    done = smoke("fake", "2")
    assert done.returncode == 0, done.stderr
    assert "smoke: 2 of 2 passed on fake" in done.stdout


def test_smoke_fails_when_hostboxd_cannot_start():
    assert smoke("firecracker", "1").returncode != 0


@pytest.mark.docker
def test_smoke_passes_20_of_20_on_docker():
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        done = smoke("docker", "20")
    assert done.returncode == 0, done.stderr
    assert "smoke: 20 of 20 passed on docker" in done.stdout
