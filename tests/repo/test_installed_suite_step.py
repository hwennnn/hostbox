"""The installed suite step: the host's sbin tools, and what it says the suite left."""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/installed-isolation.sh"
# sudo runs `sed` for the pool's slots, `env` for pytest, whose PATH it records, and
# `grep` for this boot in hostboxd's record of mounting /run/netns.
SUDO = """#!/bin/sh
case "$1" in
sed) echo 20 ;;
env) for word; do case "$word" in PATH=*) echo "${word#PATH=}" >"$SAID" ;;
    TMPDIR=*) echo "${word#TMPDIR=}" >"$SAID.tmp" ;; esac; done ;;
grep) exit "$RECORDED" ;;
mktemp) [ -z "$NO_TEMP" ] || exit 1; echo /var/tmp/hostbox-isolation.test ;;
rm) echo "$*" >>"$SAID.rm" ;;
esac
case "$1:$KILLED" in env:1) kill -TERM "$PPID" ;; esac
"""
# /run/netns before the suite, then after it.
FINDMNT = """#!/bin/sh
if [ -e "$SAID.seen" ]; then echo "$AFTER"; else touch "$SAID.seen"; echo "$BEFORE"; fi
"""
MOUNT = "/run/netns tmpfs[/netns] tmpfs rw,nosuid,nodev,noexec"


def suite(tmp_path, before="", after="", recorded=1, no_temp="", killed=""):
    tools = tmp_path / "tools"
    tools.mkdir()
    (tmp_path / ".venv").mkdir()
    stand_ins = {"sudo": SUDO, "nproc": "#!/bin/sh\necho 4\n", "findmnt": FINDMNT}
    for name, body in stand_ins.items():
        (tools / name).write_text(body)
        (tools / name).chmod(0o755)
    # A non-root user's PATH on Debian: /usr/sbin and /sbin are root's alone.
    env = os.environ | {
        "PATH": f"{tools}:/usr/local/bin:/usr/bin:/bin", "SAID": str(tmp_path / "said"),
        "BEFORE": before, "AFTER": after, "RECORDED": str(recorded),
        "NO_TEMP": no_temp, "KILLED": killed,
    }  # fmt: skip
    return subprocess.run(
        ["bash", str(SCRIPT), "suite"], capture_output=True, text=True, env=env,
        cwd=tmp_path,
    )  # fmt: skip


def test_the_suite_gives_pytest_the_sbin_folders_a_debian_user_lacks(tmp_path):
    done = suite(tmp_path)
    assert done.returncode == 0, done.stderr
    folders = (tmp_path / "said").read_text().strip().split(":")
    assert {"/usr/local/sbin", "/usr/sbin", "/sbin"} <= set(folders), folders


def test_the_suite_keeps_its_rigs_off_a_tmp_that_is_tmpfs_nodev(tmp_path):
    """Debian 13 mounts /tmp as tmpfs with nodev, where a control's jailer can make no
    device for its microVM."""
    done = suite(tmp_path)
    assert done.returncode == 0, done.stderr
    folder = (tmp_path / "said.tmp").read_text().strip()
    assert folder.startswith("/var/tmp/"), folder


@pytest.mark.parametrize(
    "before, after, recorded, passed",
    [("", MOUNT, 0, True), ("", MOUNT, 1, False), (MOUNT, MOUNT, 1, True),
     (MOUNT, "", 0, False), ("", f"{MOUNT}\n{MOUNT}", 0, False)],
    ids=["hostboxd-mounted-it", "nobody-recorded-it", "kept", "unmounted",
         "stacked-on-hostboxd's"],
)
def test_the_suite_owns_a_netns_mount_only_hostboxd_did_not_record(
    tmp_path, before, after, recorded, passed
):
    """On a fresh boot the installed hostboxd's first namespace mounts /run/netns and
    records the boot: that mount is its own, not one the suite left."""
    done = suite(tmp_path, before, after, recorded)
    assert (done.returncode == 0) is passed, done.stderr
    assert ("the suite left /run/netns" in done.stderr) is not passed


def test_the_suite_runs_no_pytest_without_its_rigs_folder(tmp_path):
    # Review: a failed removal before mkdir let pytest run with a TMPDIR not made.
    done = suite(tmp_path, no_temp="1")
    assert done.returncode != 0 and "no folder for the rigs" in done.stderr
    assert not (tmp_path / "said").exists()


@pytest.mark.parametrize("killed", ["", "1"], ids=["ended", "terminated"])
def test_the_suite_removes_its_rigs_folder_however_it_ends(tmp_path, killed):
    # Review: a SIGTERM during pytest left the folder.
    done = suite(tmp_path, killed=killed)
    assert done.returncode == (143 if killed else 0), done.stderr
    removed = (tmp_path / "said.rm").read_text()
    assert "/var/tmp/hostbox-isolation.test" in removed
