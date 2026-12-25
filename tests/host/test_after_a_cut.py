import json
import sqlite3
import tomllib
from contextlib import closing
from dataclasses import replace

import pytest
from install_fakes import FACTS, recovered, release_at

from hostbox.cli import doctor
from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host import own
from hostbox.host.checks import Verdict, report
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
SLICE_UNIT = "etc/systemd/system/hostbox.slice"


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


def budget(machine) -> int:
    return tomllib.loads((machine.root / CONFIG).read_text())["pool"]["mem_budget_mib"]


def test_a_recovery_keeps_the_budget_the_slice_holds_and_asks_nothing(
    box, machine, release, tmp_path, capsys
):
    host.install(box, release, FACTS)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS, SCHEMA_VERSION)
    host.resize(box, replace(FACTS, mem_available_mib=5500), lambda *_: True)
    asked, err = recovered(box, machine, newer, capsys)
    assert not asked and budget(machine) == 2048 != 11776
    assert "2048 MiB for machines from the MemoryMax of hostbox.slice on disk" in err
    live = machine.root / "sys/fs/cgroup/hostbox.slice/memory.max"
    live.parent.mkdir(parents=True)
    live.write_text(f"{563 << 20}\n")
    unit = machine.root / SLICE_UNIT
    unit.write_text(unit.read_text().replace("MemoryMax=2252M\n", ""))
    asked, err = recovered(box, machine, newer, capsys)
    assert not asked and budget(machine) == 512
    assert "512 MiB for machines from the MemoryMax of the running hostbox.slice" in err
    live.unlink()
    asked, _ = recovered(box, machine, newer, capsys, replace(FACTS, cpus=2))
    assert not asked and budget(machine) == 512


def test_with_no_backup_the_slice_keeps_the_budget_and_asks_to_change_its_cpus(
    box, machine, release, capsys
):
    host.install(box, release, replace(FACTS, mem_available_mib=5500))
    asked, err = recovered(box, machine, release, capsys)
    assert not asked and budget(machine) == 2048
    assert "--dedicated" in err
    (machine.root / CONFIG).unlink()
    with pytest.raises(host.Refused, match="nothing is changed"):
        fewer = replace(FACTS, cpus=4)
        host.install(box, release, fewer, resized=lambda *p: asked.append(p))
    [(now, new)] = asked
    assert (now.slice_cpus, new.slice_cpus, new.mem_budget_mib) == (7, 3, 2048)
    assert not (machine.root / CONFIG).exists()


def cut(*_):
    raise OSError("cut")


def limits(machine) -> tuple[int, int, int, int]:
    config = tomllib.loads((machine.root / CONFIG).read_text())
    pool, most = config["pool"], config["limits"]["max_machine_mem_mib"]
    return pool["mem_budget_mib"], pool["max_instances"], most, pool["vcpu_budget"]


def test_an_upgrade_after_a_recovery_applies_what_the_slice_holds_or_asks(
    box, machine, release, tmp_path
):
    host.install(box, release, replace(FACTS, mem_available_mib=5500))
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS, SCHEMA_VERSION)
    host.resize(box, FACTS, lambda *_: True)
    (machine.root / CONFIG).unlink()
    newest = release_at(tmp_path / "newest", "0.3.0", "cccccccccccc", b"newest")
    live = machine.root / "sys/fs/cgroup/hostbox.slice/memory.max"
    live.parent.mkdir(parents=True)
    live.write_text("max\n")
    asked = []
    with pytest.raises(host.Refused, match="nothing is changed"):
        host.install(box, newest, FACTS, resized=lambda *p: asked.append(p))
    assert len(asked) == 1 and not (machine.root / CONFIG).exists()
    assert host.installed_version(box) == "0.2.0"
    live.unlink()
    machine.calls.clear()
    host.install(box, newest, FACTS, resized=lambda *p: asked.append(p))
    assert len(asked) == 1 and host.installed_version(box) == "0.3.0"
    assert limits(machine)[0] == 11776
    assert "MemoryMax=12953M" in (machine.root / SLICE_UNIT).read_text()
    assert not [call for call in machine.calls if "set-property" in call]


def test_a_recovery_keeps_the_caps_the_backup_saved(box, machine, release, tmp_path):
    host.install(box, release, FACTS)
    config = machine.root / CONFIG
    text = config.read_text().replace("max_instances = 22", "max_instances = 2")
    config.write_text(text.replace("mem_mib = 8192", "mem_mib = 1024"))
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS, SCHEMA_VERSION)
    config.unlink()
    asked = []
    host.install(box, newer, FACTS, resized=lambda *p: asked.append(p))
    assert not asked and limits(machine) == (11776, 2, 1024, 56)


@pytest.mark.parametrize("torn", [None, NOT_TEXT])
def test_a_run_that_stops_before_it_is_accepted_leaves_the_config_to_recover(
    box, machine, release, tmp_path, monkeypatch, capsys, torn
):
    host.install(box, release, FACTS)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS, SCHEMA_VERSION)
    config, unit = machine.root / CONFIG, machine.root / SLICE_UNIT
    config.unlink() if torn is None else config.write_bytes(torn)
    unit.unlink()

    def found() -> bytes | None:
        return config.read_bytes() if config.exists() else None

    with pytest.raises(host.Refused, match="A downgrade is a rollback"):
        host.install(box, release, FACTS, resized=lambda *_: True)
    assert found() == torn
    with monkeypatch.context() as patched:
        patched.setattr(host, "rerun_wall", cut)
        with pytest.raises(OSError, match="cut"):
            host.install(box, newer, FACTS, resized=lambda *_: True)
    assert found() == torn
    asked = []
    with pytest.raises(host.Refused, match="nothing is changed"):
        host.install(box, newer, FACTS, resized=lambda *p: asked.append(p))
    assert len(asked) == 1 and found() == torn and not unit.exists()
    assert "nothing on the host holds the memory" in capsys.readouterr().err
    host.install(box, newer, FACTS, resized=lambda *_: True)
    assert limits(machine)[0] == 11776 and unit.exists()


def test_a_recovery_short_of_memory_keeps_the_held_budget_and_doctor_warns(
    box, machine, release, capsys
):
    host.install(box, release, FACTS)
    short = replace(FACTS, mem_available_mib=2000)
    asked, _ = recovered(box, machine, release, capsys, short)
    assert not asked and limits(machine) == (11776, 22, 8192, 56)
    now = host.pool_memory(box, short, lambda: None)
    [memory] = [row for row in report(short, now=now).findings if row.check == "Memory"]
    assert memory.verdict is Verdict.WARN and "sudo hostbox host resize" in memory.said


def test_a_rollback_after_a_recovered_upgrade_gets_a_config_and_unit_that_agree(
    box, machine, release, tmp_path, monkeypatch
):
    host.install(box, release, FACTS)
    live = machine.root / "sys/fs/cgroup/hostbox.slice/memory.max"
    live.parent.mkdir(parents=True)
    live.write_text(f"{12953 << 20}\n")
    unit = machine.root / SLICE_UNIT
    with monkeypatch.context() as patched, pytest.raises(OSError, match="cut"):
        patched.setattr(host, "apply", cut)
        host.resize(box, replace(FACTS, mem_available_mib=5500), lambda *_: True)
    assert "MemoryMax=2252M" in unit.read_text()
    (machine.root / CONFIG).unlink()
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.install(box, newer, FACTS, resized=lambda *_: True)
    host.rollback(box, lambda *_: True)
    assert host.installed_version(box) == "0.1.0" and limits(machine)[0] == 2048
    assert "MemoryMax=2252M" in unit.read_text()
