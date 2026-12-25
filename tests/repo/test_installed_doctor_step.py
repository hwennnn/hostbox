"""The installed doctor step passes an unproven verdict unless strict."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/installed-isolation.sh"


@pytest.mark.parametrize(
    "said, strict, passed",
    [(0, "", True), (1, "", False), (6, "", True), (6, "1", False), (0, "1", True),
     (3, "", False)],  # 3 is a refused token: no row ran
)
def test_the_doctor_step_fails_on_unproven_only_when_strict(
    tmp_path, said, strict, passed
):
    (tmp_path / "sudo").write_text('#!/bin/sh\nexec "$@"\n')
    (tmp_path / "hostbox").write_text(f"#!/bin/sh\necho \"$*\"\nexit {said}\n")
    for tool in ("sudo", "hostbox"):
        (tmp_path / tool).chmod(0o755)
    env = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}", "HOSTBOX_ISOLATION_STRICT": strict,
    }  # fmt: skip
    done = subprocess.run(
        ["bash", str(SCRIPT), "doctor"], capture_output=True, text=True, env=env
    )
    assert done.stdout == "doctor --isolation\n"
    assert (done.returncode == 0) is passed
