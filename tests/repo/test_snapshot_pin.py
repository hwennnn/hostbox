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
    # Both ways on, and the second in an order that ends in a release: a pin moved and
    # not committed is refused next.
    said = done.stderr
    assert "HOSTBOX_OLD_SNAPSHOT=1 make release" in said
    steps = ("snapshot-pin.sh bump\n", "git commit ", "make release\n")
    after = said[said.index("  2. ") :]
    assert sorted(steps, key=after.index) == list(steps)
    assert not (tmp_path / "out").exists()
    env["HOSTBOX_OLD_SNAPSHOT"] = "1"
    done = subprocess.run(argv, cwd=tmp_path, env=env, capture_output=True, text=True)
    # It goes on, and stops at what the copy lacks: no pyproject.toml, or not Linux.
    assert "building on it anyway" in done.stderr
    assert not (tmp_path / "out").exists()


def judged(script, *, release=False):
    """What the gate says of the pin's age and whether it fails, or None if fresh."""
    done = subprocess.run(["sh", str(script), "check"], capture_output=True, text=True)
    if done.returncode:
        stale = done.returncode == 1 and "days old, past" in done.stderr
        return done.stderr.strip(), release or not stale
    days = int(done.stdout)
    if days <= MAX_DAYS - 7:
        return None
    left = MAX_DAYS + 1 - days
    said = (
        f"the Debian snapshot pin is {days} days old, and scripts/release.sh refuses "
        f"it in {left} days: run scripts/snapshot-pin.sh bump, rebuild base and dev, "
        "and commit the pin"
    )
    return said, False


@pytest.mark.parametrize(
    ("days_old", "fails"),
    [(-1, True), (MAX_DAYS - 7, None), (MAX_DAYS - 6, False),
     (MAX_DAYS, False), (MAX_DAYS + 1, False)],
)
def test_the_gate_warns_about_age_but_rejects_a_future_pin(tmp_path, days_old, fails):
    tree(tmp_path, days_old)
    said = judged(tmp_path / "scripts/snapshot-pin.sh")
    assert (said and said[1]) == fails
    if said and days_old >= 0:
        assert "scripts/snapshot-pin.sh bump" in said[0]


def test_only_a_release_fails_for_age(tmp_path):
    tree(tmp_path, MAX_DAYS + 1)
    assert judged(tmp_path / "scripts/snapshot-pin.sh", release=True)[1]


def test_the_snapshot_pin_in_this_checkout():
    if said := judged(SCRIPT, release=os.getenv("RELEASE") == "true"):
        if said[1]:
            pytest.fail(said[0], pytrace=False)
        warnings.warn(said[0], stacklevel=1)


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


SETTLE_HOURS = 48


def settled_day(hours=SETTLE_HOURS):
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y%m%d")


def bump(tmp_path, *day):
    argv = ["sh", str(tmp_path / "scripts/snapshot-pin.sh"), "bump", *day]
    return subprocess.run(argv, env=fake_curl(tmp_path), capture_output=True, text=True)


@pytest.mark.parametrize("named", [True, False])
def test_bump_sets_the_pin_and_the_index_dates(tmp_path, named):
    tree(tmp_path, 3)
    day = settled_day()
    done = bump(tmp_path, *([day] if named else []))
    assert done.returncode == 0, done.stderr
    assert "hostbox template build base" in done.stdout
    script = (tmp_path / "templates/base/snapshot.sh").read_text()
    assert script.count(f"{day}T000000Z") == 1
    for suite, date in DATES.items():
        assert f"{suite}) date='{date}';;" in script
    fetched = (tmp_path / "bin/fetched").read_text().split()
    site = "https://snapshot.debian.org/archive"
    assert fetched == [
        f"{site}/debian/{day}T000000Z/dists/trixie/InRelease",
        f"{site}/debian/{day}T000000Z/dists/trixie-updates/InRelease",
        f"{site}/debian-security/{day}T000000Z/dists/trixie-security/InRelease",
    ]


def refused(tmp_path, day, why):
    before = (tmp_path / "templates/base/snapshot.sh").read_text()
    done = bump(tmp_path, day)
    assert done.returncode == 2
    assert why in done.stderr
    assert (tmp_path / "templates/base/snapshot.sh").read_text() == before
    assert not (tmp_path / "bin/fetched").exists()


@pytest.mark.parametrize("hours", [0, 24, None])
def test_bump_refuses_a_day_whose_snapshot_can_still_change(tmp_path, hours):
    """The archive imports some runs hours late under the times they were made, so a
    snapshot from less than 48 hours ago can still change its indices."""
    tree(tmp_path, 3)
    day = "29990101" if hours is None else settled_day(hours)
    refused(tmp_path, day, f"less than {SETTLE_HOURS} hours ago")


@pytest.mark.parametrize("when", ["20200101", "2026-12-02", "behind"])
def test_bump_refuses_a_day_too_old_or_behind_a_settled_pin(tmp_path, when):
    tree(tmp_path, 3)
    day = settled_day(24 * 5) if when == "behind" else when
    why = {"20200101": f"more than {MAX_DAYS} days", "behind": "before the pin"}
    refused(tmp_path, day, why.get(when, "usage"))


def test_bump_goes_back_from_a_pin_whose_snapshot_could_still_change(tmp_path):
    tree(tmp_path, 1)
    day = settled_day(24 * 3)
    done = bump(tmp_path, day)
    assert done.returncode == 0, done.stderr
    pin = (tmp_path / "templates/base/snapshot.sh").read_text()
    assert f"snapshot={day}T000000Z" in pin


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
