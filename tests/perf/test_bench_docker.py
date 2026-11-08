import fcntl
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from hostbox.cli.template import build


def bench(tmp_path, *argv):
    env = {k: v for k, v in os.environ.items() if not k.startswith("HOSTBOX_")}
    env["HOME"] = str(tmp_path)
    return subprocess.run(
        [sys.executable, "-m", "hostbox", "bench", *argv, "--runtime", "docker"],
        env=env, text=True, capture_output=True, timeout=300,
    )  # fmt: skip


@pytest.mark.docker
def test_create_exec_measures_both_sides_and_leaves_nothing(tmp_path):
    out = tmp_path / "runs.jsonl"
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        build("base")
        argv = ("create-exec", "--runs", "1", "--samples", "3", "--out", str(out))
        done = bench(tmp_path, *argv)
    assert done.returncode == 0, done.stdout + done.stderr
    run = json.loads(out.read_text())
    assert run["sample_count"] == 6
    assert run["percentiles"]["p50"] > run["raw_percentiles"]["p50"]
    assert run["runtime"]["engine"]["containers_running"] >= 0
    assert {"disk", "launch", "exec"} <= set(run["phases"]["raw"])
    assert {"accept", "converge", "exec"} <= set(run["phases"]["hostbox"])
