import hashlib
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path

import pytest

from hostbox.host.install import connect_lines

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / "install.sh"
SCRIPTS = (SCRIPT, *ROOT.glob("scripts/release*.sh"), ROOT / "scripts/install-job.sh")
SCRIPTS += (ROOT / "scripts/journey.sh", *ROOT.glob("scripts/lima/busy-server*.sh"))
TEMPLATE = ROOT / "templates/base"
BRANCH = re.compile(r"(^|\s)(if|case|while|for|until)\s|&&|\|\|")


def after_the_preflight():
    return SCRIPT.read_text().split("# preflight: end\n", 1)[1]


def without_the_preflight(**values):
    head, rest = SCRIPT.read_text().split("# preflight: nothing above", 1)
    given = "".join(f"{name}={value}\n" for name, value in values.items())
    return f"{head}{given}{rest.split('# preflight: end', 1)[1]}"


def test_the_tarball_decides_no_owner_or_mode():
    assert "tar --no-same-owner --no-same-permissions -xzf" in after_the_preflight()


def test_the_install_job_stops_on_a_failed_build(tmp_path):
    (tmp_path / "make").write_text("#!/bin/sh\nexit 2\n")
    (tmp_path / "make").chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"}
    job = ["sh", str(ROOT / "scripts/install-job.sh")]
    done = subprocess.run(job, cwd=tmp_path, capture_output=True, text=True, env=env)
    assert done.returncode and "the release failed" in done.stderr


def test_the_install_job_accepts_what_a_default_install_prints(tmp_path):
    job = (ROOT / "scripts/install-job.sh").read_text()
    check = next(line for line in job.splitlines() if "no connect line" in line)
    printed = connect_lines(None, "owner", "host", False, lambda: "unused")
    (tmp_path / "install.log").write_text(f"Docker runs it.\n{printed}\n")
    done = subprocess.run(
        ["sh", "-c", f"fail() {{ exit 1; }}\n{check}"], cwd=tmp_path
    )  # fmt: skip
    assert done.returncode == 0


def test_install_sh_has_no_logic():
    assert "uv" in after_the_preflight()
    assert not BRANCH.search(after_the_preflight())
    done = subprocess.run(
        [shutil.which("shellcheck"), "--shell=sh", *SCRIPTS],
        capture_output=True, text=True,
    )  # fmt: skip
    assert done.returncode == 0, done.stdout


def test_install_sh_stops_with_the_reason_and_says_what_is_missing():
    done = subprocess.run(["sh", str(SCRIPT)], capture_output=True, text=True, cwd=ROOT)
    assert done.returncode == 1
    assert done.stderr.startswith("hostbox: ")


def test_install_sh_verifies_before_it_unpacks():
    lines = after_the_preflight().splitlines()
    check = next(i for i, line in enumerate(lines) if line.endswith("| check"))
    unpack = next(i for i, line in enumerate(lines) if line.startswith("tar "))
    assert check < unpack


def sha256(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("change", [None, "tarball", "sums", "unlisted"])
def test_install_sh_checks_the_sums_then_the_tarball(tmp_path, change):
    tarball = tmp_path / "hostbox-1.0.0-linux-amd64.tar.gz"
    tarball.write_bytes(b"release")
    other = f"{sha256(b'other')}  x{tarball.name}\n"
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(f"{sha256(b'release')}  {tarball.name}\n{other}")
    stamp = sha256(sums.read_bytes())
    if change in ("tarball", "sums"):
        tarball.write_bytes(b"changed")
    if change == "sums":
        sums.write_text(f"{sha256(b'changed')}  {tarball.name}\n{other}")
    if change == "unlisted":
        sums.write_text(other)
        stamp = sha256(sums.read_bytes())
    given = {"SHA256": stamp, "tarball": tarball, "sums": sums, "platform": "true"}
    done = subprocess.run(
        ["sh", "-c", without_the_preflight(**given)], capture_output=True
    )
    assert (done.returncode == 0) == (change is None), done.stderr


STUB_TAR = """#!/bin/sh
while [ "$1" != -C ]; do shift; done
mkdir -p "$2/venv/bin"
printf '#!/bin/sh\\n' >"$2/uv"
printf '#!/bin/sh\\necho "$@" >"%s"\\n' >"$2/venv/bin/hostbox"
chmod +x "$2/uv" "$2/venv/bin/hostbox"
"""


def test_install_sh_hands_the_tarball_and_its_checked_hash_over(tmp_path):
    tarball = tmp_path / "hostbox-1.0.0-linux-amd64.tar.gz"
    tarball.write_bytes(b"release")
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(f"{sha256(b'release')}  {tarball.name}\n")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/tar").write_text(STUB_TAR % (tmp_path / "handed"))
    (tmp_path / "bin/tar").chmod(0o755)
    stamp = sha256(sums.read_bytes())
    given = {"SHA256": stamp, "tarball": tarball, "sums": sums, "platform": "Linux"}
    script = without_the_preflight(**given)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    done = subprocess.run(["sh", "-c", script, "sh", "--force"], env=env)
    assert done.returncode == 0
    handed = (tmp_path / "handed").read_text().split()
    assert handed == [
        "host", "install", "--from", str(tarball), "--sha256", sha256(b"release"),
        "--force",
    ]  # fmt: skip


def test_the_base_template_builds_on_a_distribution_engine():
    assert "--chmod" not in (TEMPLATE / "Dockerfile").read_text()
    for name in ("hostbox-init", "hostbox-job"):
        assert os.access(TEMPLATE / name, os.X_OK)


@pytest.mark.parametrize("ending", [signal.SIGHUP, signal.SIGTERM])
def test_a_dropped_session_or_sigterm_removes_install_shs_unpack(tmp_path, ending):
    tarball = tmp_path / "hostbox-1.0.0-linux-amd64.tar.gz"
    tarball.write_bytes(b"release")
    sums = tmp_path / "SHA256SUMS"
    sums.write_text(f"{sha256(b'release')}  {tarball.name}\n")
    (tmp_path / "bin").mkdir()
    stub = STUB_TAR.replace('echo "$@" >"%s"', 'echo "$0" >"%s"; exec sleep 30')
    (tmp_path / "bin/tar").write_text(stub % (tmp_path / "running"))
    (tmp_path / "bin/tar").chmod(0o755)
    given = {"SHA256": sha256(sums.read_bytes()), "tarball": tarball, "sums": sums,
             "platform": "Linux"}  # fmt: skip
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    script = ["sh", "-c", without_the_preflight(**given)]
    # A shell cannot trap a signal ignored when it started, as under nohup.
    run = subprocess.Popen(
        script, env=env, start_new_session=True,
        preexec_fn=lambda: signal.signal(ending, signal.SIG_DFL),
    )  # fmt: skip
    try:
        running = tmp_path / "running"
        while not (running.exists() and running.read_text().strip()):
            time.sleep(0.05)
        work = Path(running.read_text().strip()).parents[2]
        assert (work / "uv").is_file()
        os.killpg(run.pid, ending)
        run.wait(timeout=10)
    finally:
        if run.poll() is None:
            os.killpg(run.pid, signal.SIGKILL)
            run.wait()
    assert not work.exists()
