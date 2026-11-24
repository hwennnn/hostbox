import dataclasses
import json
import os
from argparse import Namespace
from importlib.metadata import version
from unittest.mock import Mock

import pytest
from cli_rig import Rig

from hostbox.cli import doctor
from hostbox.cli.doctor import contained, crowd, isolation_text
from hostbox.host.plan import VmCheck, isolation, pick_runtime
from hostbox.isolation.attacks import ATTACKS, Attack
from hostbox.isolation.lab import DidNotRun, Report


def test_doctor_says_what_it_found_and_needs_no_hostboxd(tmp_path):
    done = Rig(tmp_path)("doctor")
    assert "Traceback" not in done.stderr
    assert done.returncode in (0, 1)
    for check in ("Root", "Disk", "Port", "Other workloads"):
        assert check in done.stdout


def test_doctor_json_lists_each_check_with_its_verdict(tmp_path):
    done = Rig(tmp_path)("doctor", "--json")
    answer = json.loads(done.stdout)
    assert {"check", "verdict", "said"} == answer["findings"][0].keys()
    assert done.returncode == (0 if answer["ready"] else 1)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_doctor_on_a_mac_says_what_hostboxs_vm_can_come_to_hold(
    tmp_path, monkeypatch, capsys, platform
):
    monkeypatch.setattr("hostbox.cli.doctor.sys.platform", platform)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".lima/hostbox").mkdir(parents=True)
    (tmp_path / ".lima/hostbox/disk").write_bytes(b"\0")
    doctor.run(None, Namespace(isolation=False, json=False))
    said = "hostbox's virtual machine holds" in capsys.readouterr().out
    assert said is (platform == "darwin")


def test_version_says_the_version_and_needs_no_command(tmp_path):
    done = Rig(tmp_path)("--version")
    assert done.returncode == 0
    assert done.stdout == f"hostbox {version('hostbox')}\n"


class ScriptedLab:
    disk_limit = False
    guest_root = None
    cleaned = 0

    def __init__(self, client, crowd):
        self.crowd = crowd

    def contain(self, attack):
        return attack.strike()

    def clean(self):
        ScriptedLab.cleaned += 1


def client(max_instances=8):
    found = Mock()
    found.host.return_value = {"pool": {"maxInstances": max_instances}}
    return found


def attack(row, report=None, needs_disk_limit=False, held=True):
    return Attack(
        row, f"attack {row}", lambda: report, lambda _: held,
        needs_disk_limit=needs_disk_limit,
    )  # fmt: skip


def test_isolation_counts_a_skip_apart_and_never_as_a_pass():
    ScriptedLab.cleaned = 0
    found = contained(client(), {
        "held": attack(1, Report({})),
        "open": attack(4, needs_disk_limit=True),
    }, ScriptedLab)  # fmt: skip
    assert [row["verdict"] for row in found["rows"]] == ["held", "skipped"]
    assert found["summary"].startswith("1 held, 0 failed, 1 skipped.")
    assert "no disk_pool" in found["rows"][1]["said"]
    assert ScriptedLab.cleaned == 1


@pytest.mark.parametrize(
    "broken",
    [attack(1, Report({}, ["it slowed"])), attack(1, Report({}), held=False)],
    ids=["a-problem", "a-limit-that-never-fired"],
)
def test_isolation_fails_on_harm_or_on_a_limit_that_did_not_fire(broken):
    found = contained(client(), {"broken": broken}, ScriptedLab)
    assert found["ready"] is False
    assert found["rows"][0]["verdict"] == "failed"
    assert isolation_text(found).endswith(found["summary"])


def test_isolation_fails_an_attack_that_did_not_run():
    broken = dataclasses.replace(attack(1), strike=Mock(side_effect=DidNotRun("127")))
    row = contained(client(), {"broken": broken}, ScriptedLab)["rows"][0]
    assert (row["verdict"], row["said"]) == ("failed", "the attack did not run: 127")


def test_isolation_skips_a_crowd_it_has_no_room_for():
    lonely = dataclasses.replace(attack(7, Report({})), needs_crowd=True)
    row = contained(client(3), {"cpu": lonely}, ScriptedLab)["rows"][0]
    assert row["verdict"] == "skipped"


def test_isolation_skips_a_row_that_needs_root_in_the_guest():
    rooted = dataclasses.replace(attack(19, Report({})), needs_guest_root=True)
    found = contained(client(), {"death": rooted}, ScriptedLab)
    assert found["rows"][0]["verdict"] == "skipped"
    assert found["summary"].startswith("0 held, 0 failed, 1 skipped.")


def test_isolation_never_asks_for_harm():
    def refuses(_):
        raise AssertionError("doctor must not look for harm")

    harmless = dataclasses.replace(attack(1, Report({})), harmed=refuses)
    assert contained(client(), {"row": harmless}, ScriptedLab)["ready"]


def test_the_crowd_fits_the_pool():
    assert crowd(client(4)) == 1
    assert crowd(client(1000)) == os.cpu_count() + 1


def test_the_host_answers_the_statement_the_installer_wrote(tmp_path):
    wall = pick_runtime(VmCheck.DEVICE, False, virt="kvm")
    written = isolation(wall, nested=True)
    (tmp_path / ".hostbox").mkdir()
    lines = "".join(f"{k} = {json.dumps(v)}\n" for k, v in written.items())
    (tmp_path / ".hostbox/config.toml").write_text(f"[isolation]\n{lines}")
    rig = Rig(tmp_path).up()
    try:
        token = {"HOSTBOX_TOKEN": (tmp_path / ".hostbox/token").read_text()}
        host = json.loads(rig("status", "--json", **token).stdout)["host"]
    finally:
        rig.stop()
    assert host["isolation"] == written
    assert written["boundary"] == "shared_kernel"


def test_isolation_skips_a_row_that_reads_the_hosts_processes_without_root(monkeypatch):
    monkeypatch.setattr(doctor, "host_root", lambda: False)
    peeking = dataclasses.replace(attack(22, Report({})), needs_host_root=True)
    row = contained(client(), {"proxy": peeking}, ScriptedLab)["rows"][0]
    assert (row["verdict"], row["said"]) == ("skipped", doctor.NO_HOST_ROOT)


def test_doctor_warns_when_hostboxd_had_to_put_back_holders(monkeypatch, capsys):
    for answer, warned in (({"holdersPutBack": 3}, True), ({}, False), (None, False)):
        pool = {"/v1/pool": answer}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=pool: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=False))
        said = capsys.readouterr().out
        assert ("put back 3" in said and "label!=hostbox.hold" in said) is warned


def test_doctor_counts_missing_snapshots_and_says_to_delete_them(monkeypatch, capsys):
    listed = [{"name": n, "state": s} for n, s in (("a", "missing"), ("b", "ready"))]
    for snapshots, said_it in ((listed, "1 snapshot is missing"), (listed * 2, "2")):
        answers = {"/v1/snapshots": {"snapshots": snapshots}}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        row = next(f for f in found if f["check"] == "Snapshots")
        assert row["verdict"] == "warn" and said_it in row["said"]
        assert "hostbox snapshot rm a" in row["said"] and "rm b" not in row["said"]
    monkeypatch.setattr(doctor, "answer", lambda box, path: None)
    doctor.run(None, Namespace(isolation=False, json=True))
    found = json.loads(capsys.readouterr().out)["findings"]
    assert all(f["check"] != "Snapshots" for f in found)


class NetworkedLab(ScriptedLab):
    egress = None

    def contain(self, attack):
        NetworkedLab.seen.append((attack.row, self.egress))
        return Report({})


@pytest.mark.parametrize("root", [True, False])
def test_isolation_runs_rows_9_to_11_again_on_an_allowlist_machine(monkeypatch, root):
    monkeypatch.setattr(doctor, "host_root", lambda: root)
    NetworkedLab.seen, listed = [], doctor.ALLOWLIST
    rows = {row: attack(row, Report({})) for row in (8, 9, 10, 11)}
    found = contained(client(), rows, NetworkedLab)
    probed = [(9, listed), (11, listed)] if root else []
    assert sorted(NetworkedLab.seen, key=str) == sorted(
        [(8, None), (9, None), (10, None), (11, None), (10, listed), *probed], key=str
    )
    names = [(row["attack"], row["verdict"]) for row in found["rows"]]
    assert ("attack 10, allowlist", "held") in names
    verdict = "held" if root else "skipped"
    for row in (9, 11):
        assert (f"attack {row}, allowlist", verdict) in names


def test_isolation_prints_an_unproven_row_as_skipped_and_never_held():
    moved = attack(8, Report({}, unproven="unproven on this disk"), held=False)
    row = contained(client(), {"io": moved}, ScriptedLab)["rows"][0]
    assert (row["verdict"], row["said"]) == ("skipped", "unproven on this disk")
    harmed = attack(8, Report({}, ["it slowed"], unproven="unproven on this disk"))
    assert contained(client(), {"io": harmed}, ScriptedLab)["rows"][0]["verdict"] == (
        "failed"
    )


def test_a_held_row_8_says_what_it_tested_and_that_harm_is_shown_elsewhere():
    unchecked = ATTACKS["io_flood"].unchecked
    held = dataclasses.replace(attack(8, Report({})), unchecked=unchecked)
    row = contained(client(), {"io": held}, ScriptedLab)["rows"][0]
    assert (row["verdict"], row["said"]) == ("held", unchecked)
    assert "not slowed" in unchecked and "the suite's control, not here" in unchecked


def test_doctor_counts_orphans_and_the_bytes_they_hold(monkeypatch, capsys):
    orphans = {"disks": 1, "snapshots": 4, "foreign": 0, "bytes": 2**30}
    said = "1 orphan disk and 4 orphan snapshots that nothing of this install names "
    none = orphans | {"disks": 0, "snapshots": 0}
    for found, warns in ((orphans, True), (none, False), (None, False)):
        answers = {"/v1/pool": found and {"orphans": found}}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        rows = [f for f in found if f["check"] == "Orphans"]
        warned = [f["said"] for f in rows if f["verdict"] == "warn"]
        assert len(rows) == len(warned) == warns
        assert all(w.startswith(said + "hold 1.0 GiB") and "gc" in w for w in warned)
