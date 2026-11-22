import json
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at

from hostbox.cli import doctor
from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host import own
from hostbox.host.install import Options
from hostbox.host.units import MARK
from hostbox.store.store import SCHEMA_VERSION

UNFINISHED = (
    "the upgrade from 0.1.0 to 0.2.0 did not finish. Run the upgrade again to "
    "finish, or hostbox host upgrade --rollback"
)
DATA = "var/lib/hostbox"
PROXY = "http://127.0.0.1:8817"
CONFIG = "etc/hostbox/config.toml"


def said(box, monkeypatch, capsys, *argv):
    for module in (cli, doctor):
        monkeypatch.setattr(module, "target", lambda: box)
        monkeypatch.setattr(module, "probe", lambda: FACTS)
        monkeypatch.setattr(module, "held", lambda _: None)
    monkeypatch.setattr(doctor, "pruned", lambda _: ())
    capsys.readouterr()
    main(list(argv))
    out = capsys.readouterr()
    assert "Traceback" not in out.err
    return out.out


def test_status_and_doctor_say_an_upgrade_did_not_finish(
    box, machine, release, monkeypatch, capsys
):
    host.install(box, release, FACTS)
    for argv in (["host", "status"], ["doctor"]):
        assert "did not finish" not in said(box, monkeypatch, capsys, *argv)
    record = machine.root / DATA / "upgrading.json"
    record.write_text(json.dumps({"from": "0.1.0", "to": "0.2.0"}))
    for argv in (["host", "status"], ["doctor"]):
        assert UNFINISHED[1:] in " ".join(said(box, monkeypatch, capsys, *argv).split())
    out = said(box, monkeypatch, capsys, "host", "status", "--json")
    assert json.loads(out)["upgrading"] == {"from": "0.1.0", "to": "0.2.0"}


SERVED = {
    "tailscale serve status --json": {
        "TCP": {"443": {"HTTPS": True}},
        "Web": {"box.tail.ts.net:443": {"Handlers": {"/": {"Proxy": PROXY}}}},
    },
    "tailscale status --json": {"Self": {"DNSName": "box.tail.ts.net."}},
}


HALF, NOT_TEXT = f"{MARK}[pool]\nmem".encode(), MARK.encode() + b"\xff\xfe"
TORN = [None, b"", b"\0" * 64, HALF, NOT_TEXT]


@pytest.mark.parametrize("torn", TORN)
def test_a_rerun_with_no_config_recovers_what_the_host_still_holds(
    box, machine, release, tmp_path, capsys, torn
):
    def tailnet(argv):
        said = SERVED.get(" ".join(map(str, argv)))
        return json.dumps(said) if said else machine(argv)

    exposed = replace(box, run=tailnet)
    facts = replace(FACTS, dedicated=True)
    host.install(exposed, release, facts, Options(dedicated=True))
    config = machine.root / CONFIG
    with config.open("a") as file:
        file.write('\n[server]\nallowed_hosts = ["box.tail.ts.net"]\n')
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(exposed, newer, facts, SCHEMA_VERSION)
    before = tomllib.loads(config.read_text())
    with closing(sqlite3.connect(machine.root / DATA / "hostbox.sqlite3")) as data:
        data.execute("UPDATE meta SET runtime = 'docker'")
        data.commit()
    config.unlink() if torn is None else config.write_bytes(torn)
    capsys.readouterr()
    host.install(exposed, newer, FACTS)
    after = tomllib.loads(config.read_text())
    assert after == before and after["pool"]["dedicated"] is True
    assert after["server"]["allowed_hosts"] == ["box.tail.ts.net"]
    err = " ".join(capsys.readouterr().err.split())
    assert "config.toml was missing or torn" in err and "runtime docker from" in err
    assert "as it was at the upgrade from 0.1.0" in err and "host resize" in err


def test_with_no_backup_it_keeps_the_guest_uids_and_says_what_it_lost(
    box, machine, release, tmp_path, capsys
):
    host.install(box, release, FACTS)
    subuid, config = machine.root / "etc/subuid", machine.root / CONFIG
    rows = subuid.read_text().replace(":200000:", ":7000000:")
    subuid.write_text(rows)
    (machine.root / "etc/subgid").write_text(rows)
    config.write_bytes(f"{MARK}[pool]\n".encode())
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    with pytest.raises(host.Refused, match="config.toml is torn: hostbox host install"):
        host.upgrade(box, newer, FACTS)
    capsys.readouterr()
    host.install(box, release, FACTS)
    assert tomllib.loads(config.read_text())["guests"]["first_uid"] == 7_000_000
    assert subuid.read_text() == rows
    err = " ".join(capsys.readouterr().err.split())
    assert "not whether this host was dedicated" in err and "--dedicated" in err


def test_the_next_install_removes_temporaries_a_cut_left(box, machine, release):
    host.install(box, release, FACTS)
    data = machine.root / DATA
    (data / "backup").mkdir(exist_ok=True)
    left = [
        data / ".hostbox.sqlite3.k3j_9x2a.tmp",
        data / "backup/.0.1.0.sqlite3.ab12cd_e",
    ]
    kept = [data / ".hostbox.sqlite3.notours", data / "backup/.0.1.0.sqlite3.short"]
    for path in left + kept:
        path.write_bytes(b"half a database")
    host.install(box, release, FACTS)
    assert not any(path.exists() for path in left)
    assert all(path.exists() for path in kept)


def test_an_empty_unit_does_not_make_a_disk_image_hostboxs(box, machine, release):
    """Only a torn config is taken as hostbox's to write again: the pool image is
    owned through its unit's mark, and an empty unit proves nothing."""
    host.install(box, release, FACTS)
    unit, image = box.at(own.POOL_UNIT), box.at(own.POOL_IMAGE)
    unit.write_bytes(b"")
    image.write_bytes(b"someone else's disk")
    assert not own.pool_image(box, image)
