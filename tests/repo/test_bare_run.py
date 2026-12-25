"""A pytest run that names no markers runs only what needs nothing but Python: a
bare run on a shared computer must not build images on its engine or boot guests."""

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).parents[2]
DOCKER = "tests/crash/test_smoke.py"


def ran(*argv: str) -> str:
    command = [sys.executable, "-m", "pytest", "-q", "-rs", "--co", *argv]
    done = subprocess.run(command, cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.stdout + done.stderr


def test_a_run_with_no_markers_leaves_out_what_needs_an_engine_or_a_host():
    # Include folders named after markers. Their unmarked tests must still run.
    collected = ran(DOCKER, "tests/isolation", "tests/load")
    assert "test_smoke_passes_on_fake" in collected
    assert "test_smoke_passes_20_of_20_on_docker" not in collected
    assert "test_the_declared_control_drops" in collected
    assert "test_a_guest_filling_its_quota" not in collected
    assert "test_a_latency_target_is_the_worst_run" in collected


def test_naming_the_marker_or_the_test_runs_it():
    named = f"{DOCKER}::test_smoke_passes_20_of_20_on_docker"
    for chosen in ((DOCKER, "-m", "docker"), (named,)):
        assert "test_smoke_passes_20_of_20_on_docker" in ran(*chosen)
