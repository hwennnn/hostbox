import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).parent
STAND_IN = """
import pytest
@pytest.fixture
def lab():
    return None
def test_fork_bomb_is_contained(lab):
    pass
def test_io_flood_is_contained(lab):
    pytest.skip("unproven on this disk: the disk's own speed moved")
def test_disk_fill_is_contained(lab):
    pytest.skip("needs a disk_pool on an XFS filesystem with project quotas")
def test_fork_bomb_harms_without_pids_limit():
    pass
def test_cpu_spin_harms_without_cpu_limit():
    pytest.skip("unshown: the VMM's manager threads used 0.01 CPUs")
"""


def suite(tmp_path, *tests, strict="", name="test_attacks.py", stand_in=STAND_IN):
    (tmp_path / "conftest.py").write_text("from tally import *  # noqa: F403\n")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / name).write_text(stand_in + "".join(tests))
    env = os.environ | {"PYTHONPATH": str(HERE), "HOSTBOX_ISOLATION_STRICT": strict}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        capture_output=True, text=True, env=env, cwd=tmp_path,
    )  # fmt: skip


COUNTED = (
    "isolation: 1 held, 0 failed, 1 unproven, 1 skipped; "
    "controls: 1 harmed, 0 failed, 1 unshown, 0 skipped"
)


def test_the_last_line_counts_held_failed_and_unproven_and_passes_by_default(tmp_path):
    done = suite(tmp_path)
    assert done.stdout.splitlines()[-1] == f"{COUNTED}."
    assert done.returncode == 0


def test_strict_fails_a_run_with_a_row_never_shown(tmp_path):
    done = suite(tmp_path, strict="1")
    assert done.stdout.splitlines()[-1] == (
        f"{COUNTED}. HOSTBOX_ISOLATION_STRICT=1: a row or a control not shown fails."
    )
    assert done.returncode == 1


def test_a_failure_counts_once_though_its_teardown_fails_too(tmp_path):
    broken = """
@pytest.fixture
def leaks():
    yield
    raise RuntimeError("teardown")
def test_memory_flood_is_contained(lab, leaks):
    assert False
"""
    done = suite(tmp_path, broken)
    assert done.stdout.splitlines()[-1].startswith(
        "isolation: 1 held, 1 failed, 1 unproven, 1 skipped;"
    )
    assert done.returncode == 1


@pytest.mark.parametrize("strict", ["", "1"])
def test_a_run_of_other_tests_prints_no_line_and_strict_leaves_it(tmp_path, strict):
    done = suite(tmp_path, strict=strict, name="test_other.py")
    assert "isolation:" not in done.stdout
    assert done.returncode == 0


def test_strict_fails_a_row_skipped_for_want_of_room(tmp_path):
    roomless = """
import pytest
@pytest.fixture
def lab():
    return None
def test_fork_bomb_is_contained(lab):
    pass
def test_cpu_spin_is_contained(lab):
    pytest.skip("no room for its machines: they need 7 GiB")
"""
    done = suite(tmp_path, strict="1", stand_in=roomless)
    assert done.stdout.splitlines()[-1] == (
        "isolation: 1 held, 0 failed, 0 unproven, 1 skipped; "
        "controls: 0 harmed, 0 failed, 0 unshown, 0 skipped. "
        "HOSTBOX_ISOLATION_STRICT=1: a row or a control not shown fails."
    )
    assert done.returncode == 1
