import os
import re
import shutil
import subprocess
import warnings
from datetime import UTC, datetime, timedelta

import pytest
from repo_docs import ROOT

PIN = ROOT / "templates/base/snapshot.sh"
SCRIPT = ROOT / "scripts/snapshot-pin.sh"
MAX_DAYS = int(re.search(r"^max_days=(\d+)$", SCRIPT.read_text(), re.M)[1])
DATES = {
    "trixie": "Sat, 10 Oct 2026 10:00:00 UTC",
    "trixie-updates": "Tue, 01 Dec 2026 01:02:03 UTC",
    "trixie-security": "Tue, 01 Dec 2026 23:59:59 UTC",
}


def tree(tmp_path, days_old: int):
    """A copy of the scripts and the pin, the pin `days_old` days before today."""
    for path in ("scripts/snapshot-pin.sh", "scripts/release.sh"):
        (tmp_path / "scripts").mkdir(exist_ok=True)
        shutil.copy(ROOT / path, tmp_path / path)
    day = (datetime.now(UTC) - timedelta(days=days_old)).strftime("%Y%m%d")
    pin = tmp_path / "templates/base/snapshot.sh"
    pin.parent.mkdir(parents=True, exist_ok=True)
    pin.write_text(re.sub(r"(?m)^snapshot=\d{8}T", f"snapshot={day}T", PIN.read_text()))
    return day


def check(tmp_path):
    argv = ["sh", str(tmp_path / "scripts/snapshot-pin.sh"), "check"]
    return subprocess.run(argv, capture_output=True, text=True)


def test_check_says_the_age_and_refuses_past_the_bound(tmp_path):
    tree(tmp_path, MAX_DAYS)
    done = check(tmp_path)
    assert (done.returncode, done.stdout) == (0, f"{MAX_DAYS}\n")
    day = tree(tmp_path, MAX_DAYS + 1)
    done = check(tmp_path)
    assert done.returncode == 1
    assert f"pin, {day}, is {MAX_DAYS + 1} days old" in done.stderr
    assert "scripts/snapshot-pin.sh bump" in done.stderr


def test_release_refuses_a_stale_pin_before_it_builds(tmp_path):
    tree(tmp_path, MAX_DAYS + 1)
    env = {k: v for k, v in os.environ.items() if k != "HOSTBOX_OLD_SNAPSHOT"}
    argv = ["sh", "scripts/release.sh"]
    done = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True)
    assert done.returncode == 1
    assert "HOSTBOX_OLD_SNAPSHOT=1" in done.stderr
    assert not (tmp_path / "out").exists()
    env["HOSTBOX_OLD_SNAPSHOT"] = "1"
    done = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True)
    # It goes on, and stops at what the copy lacks: no pyproject.toml, or not Linux.
    assert "building on it anyway" in done.stderr
    assert not (tmp_path / "out").exists()


def test_the_pin_is_not_near_the_age_a_release_refuses():
    done = subprocess.run(["sh", str(SCRIPT), "check"], capture_output=True, text=True)
    if done.returncode:
        warnings.warn(done.stderr.strip(), stacklevel=1)
    elif (days := int(done.stdout)) > MAX_DAYS - 7:
        warnings.warn(
            f"the Debian snapshot pin is {days} days old, and scripts/release.sh "
            f"refuses it in {MAX_DAYS + 1 - days} days: scripts/snapshot-pin.sh bump",
            stacklevel=1,
        )


def fake_curl(tmp_path):
    bin = tmp_path / "bin"
    bin.mkdir()
    cases = "".join(
        f"    */dists/{suite}/InRelease) echo 'Date: {date}';;\n"
        for suite, date in DATES.items()
    )
    curl = bin / "curl"
    curl.write_text(
        '#!/bin/sh\nfor url; do :; done\necho "$url" >> "$(dirname "$0")/fetched"\n'
        f'case "$url" in\n{cases}    *) exit 22;;\nesac\n'
    )
    curl.chmod(0o755)
    return {**os.environ, "PATH": f"{bin}:{os.environ['PATH']}"}


def test_bump_sets_the_pin_and_the_index_dates(tmp_path):
    tree(tmp_path, 3)
    env = fake_curl(tmp_path)
    today = datetime.now(UTC).strftime("%Y%m%d")
    argv = ["sh", str(tmp_path / "scripts/snapshot-pin.sh"), "bump", today]
    done = subprocess.run(argv, env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "hostbox template build base" in done.stdout
    script = (tmp_path / "templates/base/snapshot.sh").read_text()
    assert script.count(f"{today}T000000Z") == 1
    for suite, date in DATES.items():
        assert f"{suite}) date='{date}';;" in script
    fetched = (tmp_path / "bin/fetched").read_text().split()
    site = "https://snapshot.debian.org/archive"
    assert fetched == [
        f"{site}/debian/{today}T000000Z/dists/trixie/InRelease",
        f"{site}/debian/{today}T000000Z/dists/trixie-updates/InRelease",
        f"{site}/debian-security/{today}T000000Z/dists/trixie-security/InRelease",
    ]


@pytest.mark.parametrize("when", ["20200101", "2026-12-02", "29990101"])
def test_bump_refuses_a_date_behind_the_pin_or_ahead_of_today(tmp_path, when):
    tree(tmp_path, 3)
    before = (tmp_path / "templates/base/snapshot.sh").read_text()
    argv = ["sh", str(tmp_path / "scripts/snapshot-pin.sh"), "bump", when]
    done = subprocess.run(argv, env=fake_curl(tmp_path), capture_output=True, text=True)
    assert done.returncode == 2
    assert (tmp_path / "templates/base/snapshot.sh").read_text() == before
    assert not (tmp_path / "bin/fetched").exists()


def test_the_release_records_the_pin_that_doctor_judges(tmp_path):
    from hostbox.host import debian

    assert debian.MAX_DAYS == MAX_DAYS
    day = tree(tmp_path, 3)
    argv = ["sh", str(tmp_path / "scripts/snapshot-pin.sh"), "day"]
    done = subprocess.run(argv, capture_output=True, text=True)
    assert done.stdout == f"{day[:4]}-{day[4:6]}-{day[6:]}\n"
    release = (ROOT / "scripts/release.sh").read_text()
    assert 'snapshot=$(sh "$(dirname "$0")/snapshot-pin.sh" day)' in release
    assert '"debianSnapshot": "%s"' in release
