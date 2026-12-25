import json
from datetime import date, timedelta

import pytest
from install_fakes import FACTS

from hostbox.cli import doctor
from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import debian
from hostbox.host import install as host

TODAY = date(2026, 12, 31)


def said(box, monkeypatch, capsys, *argv):
    for module in (cli, doctor):
        monkeypatch.setattr(module, "target", lambda: box)
        monkeypatch.setattr(module, "probe", lambda: FACTS)
        monkeypatch.setattr(module, "held", lambda _: None)
    monkeypatch.setattr(doctor, "pruned", lambda _: ())
    monkeypatch.setattr(debian, "today", lambda: TODAY)
    capsys.readouterr()
    main(list(argv))
    out = capsys.readouterr()
    assert "Traceback" not in out.err
    return " ".join(out.out.split())


def installed(box, release, days_old):
    manifest = json.loads((release.folder / "manifest.json").read_text())
    if days_old is not None:
        day = TODAY - timedelta(days=days_old)
        manifest["debianSnapshot"] = day.isoformat()
    (release.folder / "manifest.json").write_text(json.dumps(manifest))
    host.install(box, release, FACTS)


def test_doctor_and_status_warn_once_base_is_past_the_age(
    box, release, monkeypatch, capsys
):
    installed(box, release, debian.MAX_DAYS + 1)
    out = said(box, monkeypatch, capsys, "doctor")
    assert "warn Debian packages" in out
    assert f"from 2026-12-16, {debian.MAX_DAYS + 1} days ago" in out
    assert "sudo hostbox host upgrade --from RELEASE" in out
    out = said(box, monkeypatch, capsys, "host", "status")
    assert f"Debian packages: from 2026-12-16, {debian.MAX_DAYS + 1} days ago" in out
    assert "lack every Debian security fix since" in out
    out = said(box, monkeypatch, capsys, "host", "status", "--json")
    assert json.loads(out)["debianSnapshot"] == "2026-12-16"


def test_a_snapshot_within_the_age_is_ok(box, release, monkeypatch, capsys):
    installed(box, release, debian.MAX_DAYS)
    out = said(box, monkeypatch, capsys, "doctor")
    assert "ok Debian packages" in out
    assert f"from 2026-12-17, {debian.MAX_DAYS} days ago" in out
    assert "security fix" not in out
    out = said(box, monkeypatch, capsys, "host", "status")
    assert "Debian packages: from 2026-12-17" in out
    assert "security fix" not in out


@pytest.mark.parametrize("argv", [["doctor"], ["host", "status"]])
def test_a_release_that_records_no_snapshot_says_so(
    box, release, monkeypatch, capsys, argv
):
    installed(box, release, None)
    out = said(box, monkeypatch, capsys, *argv)
    assert "records no Debian snapshot" in out


def test_a_snapshot_from_the_future_is_not_trusted(box, release, monkeypatch, capsys):
    installed(box, release, -1)
    out = said(box, monkeypatch, capsys, "doctor")
    assert "warn Debian packages" in out and "days ago" not in out
    assert "is after today, so its age is unknown" in out


def test_the_row_speaks_of_new_machines_only(box, release, monkeypatch, capsys):
    installed(box, release, 3)
    out = said(box, monkeypatch, capsys, "doctor")
    assert "ok Debian packages" in out
    assert "a machine keeps the template it was made from" in out
