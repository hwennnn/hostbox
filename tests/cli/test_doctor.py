import contextlib
import dataclasses
import json
import os
from argparse import Namespace
from functools import partial
from importlib.metadata import version
from time import sleep
from unittest.mock import Mock

import pytest
from cli_rig import Rig

from hostbox.cli import doctor
from hostbox.cli.doctor import contained, crowd
from hostbox.client.client import HostboxError, made_here
from hostbox.host.plan import VmCheck, isolation, pick_runtime
from hostbox.isolation.attacks import ATTACKS, Attack
from hostbox.isolation.lab import DidNotRun, Lab, Report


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
    seen = []

    def __init__(self, client, crowd):
        self.crowd = crowd

    def contain(self, attack):
        return attack.strike()

    def clean(self):
        ScriptedLab.cleaned += 1


def client(max_instances=8, **slots):
    found = Mock()
    found.host.return_value = {
        "pool": {"maxInstances": max_instances}, "runtime": {"kind": "docker"},
    }  # fmt: skip
    found.request.return_value = {"slots": {
        "held": 0, "maxInstances": max_instances, "memReservedMiB": 0,
        "memBudgetMiB": 8192, "vcpusReserved": 0, "vcpuBudget": 64,
    } | slots}  # fmt: skip
    return found


def isolated(client, attacks, **flags):
    args = Namespace(isolation=True, json=False)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(doctor, "ATTACKS", attacks)
        patched.setattr(doctor, "contained", partial(contained, lab=ScriptedLab))
        return doctor.isolated(client, args)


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
    assert found["summary"].startswith(
        "1 held, 0 failed, 0 unproven, 1 skipped, 0 not applicable."
    )
    assert (found["ready"], found["verdict"]) == (False, "unproven")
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


def test_isolation_fails_an_attack_that_did_not_run():
    broken = dataclasses.replace(attack(1), strike=Mock(side_effect=DidNotRun("127")))
    row = contained(client(), {"broken": broken}, ScriptedLab)["rows"][0]
    assert (row["verdict"], row["said"]) == ("failed", "the attack did not run: 127")


SPENT = made_here("quota_exceeded", "the disk budget is spent", False)
RATE = made_here("quota_exceeded", "this token passed 600 requests a minute", True)


class RealLab(Lab):
    """The real `contain` on a stand-in client, its neighbour checks scripted."""

    neighbour = staticmethod(lambda: None)

    def __init__(self, client, crowd):
        super().__init__(client, crowd=crowd, watch_seconds=0, baseline_seconds=0.01)

    def spent(self, machine):
        return (0, (0, 0), 0)

    def neighbour_work(self, machine):
        return self.neighbour

    def health_work(self):
        return lambda: None

    def host_problems(self, attacker, already_ended):
        return []


def refusing(create=None):
    found = client()
    found.host.return_value |= {"capabilities": {"diskLimit": True}}
    found.create.side_effect = create and HostboxError(create)
    return found


def test_isolation_skips_a_row_the_disk_budget_has_no_room_to_make_machines_for():
    """No room is the install's state, not the wall's: refused while the row makes its
    machines, before any check runs, it is skipped with hostboxd's own words."""
    row = contained(refusing(SPENT), {"proxy": attack(22)}, RealLab)["rows"][0]
    assert row["verdict"] == "skipped"
    assert row["said"] == "no room for its machines: the disk budget is spent"


def test_isolation_fails_a_rate_limit_while_the_row_makes_its_machines():
    row = contained(refusing(RATE), {"proxy": attack(22)}, RealLab)["rows"][0]
    assert row["verdict"] == "failed"
    assert "600 requests a minute" in row["said"]


@pytest.mark.parametrize("refused", [RATE, SPENT])
def test_isolation_keeps_what_it_saw_failing_once_the_attack_has_begun(refused):
    """A neighbour check that failed, then any refusal during the attack: failed."""

    def broken():
        raise AssertionError("the neighbour broke")

    def strike(*_):
        sleep(0.05)
        raise HostboxError(refused)

    lab = type("Broken", (RealLab,), {"neighbour": staticmethod(broken)})
    fork = dataclasses.replace(attack(1), strike=strike)
    found = contained(refusing(), {"fork": fork}, lab)
    assert found["rows"][0]["verdict"] == found["verdict"] == "failed", found
    assert "the neighbour broke" in found["rows"][0]["said"]


def test_isolation_skips_a_crowd_it_has_no_room_for():
    lonely = dataclasses.replace(attack(7, Report({})), needs_crowd=True)
    row = contained(client(3), {"cpu": lonely}, ScriptedLab)["rows"][0]
    assert row["verdict"] == "skipped"


def test_a_row_that_needs_root_in_the_guest_is_not_applicable_and_blocks_nothing():
    rooted = dataclasses.replace(attack(19, Report({})), needs_guest_root=True)
    found = contained(client(), {"held": attack(1, Report({})), "death": rooted},
                      ScriptedLab)  # fmt: skip
    assert found["rows"][1]["verdict"] == "not applicable"
    assert found["summary"].startswith(
        "1 held, 0 failed, 0 unproven, 0 skipped, 1 not applicable."
    )
    assert (found["ready"], found["verdict"]) == (True, "ready")


def test_isolation_prints_each_row_as_its_attack_ends(capsys):
    """Eighteen minutes with nothing on the screen read as a hang."""
    shown = []

    def second():
        shown.append(capsys.readouterr().out)
        return Report({})

    rows = {"a": attack(1, Report({})), "b": dataclasses.replace(
        attack(2), strike=second)}  # fmt: skip
    isolated(client(), rows)
    assert "2 attacks" in shown[0] and "ATTACK" in shown[0]
    assert shown[0].splitlines()[-1].split() == ["1", "attack", "1", "held"]
    said = capsys.readouterr().out
    assert said.splitlines()[0].split() == ["2", "attack", "2", "held"]
    assert said.endswith("Ready: every row this install runs held.\n")


SHORT = [
    ({"held": 7, "max_instances": 8}, "up to 3 machines at once",
     "7 machines hold 7 of 8 slots", "stop 2 of them first"),
    ({"held": 1, "max_instances": 3}, "1 machine holds 1 of 3 slots",
     "stop your machine first"),
    ({"held": 2, "memReservedMiB": 7600}, "7600 of 8192 MiB", "stop them first"),
    ({"held": 1, "vcpusReserved": 62}, "62 of 64 vCPUs", "stop your machine first"),
]  # fmt: skip


@pytest.mark.parametrize(("pool", "said"), [(p, said) for p, *said in SHORT])
def test_isolation_says_which_machines_to_stop_before_it_makes_one(pool, said, capsys):
    """Its creates queued behind the owner's machines, for as long as those ran."""
    struck = dataclasses.replace(attack(1), strike=Mock())
    with pytest.raises(HostboxError) as refused:
        isolated(client(**pool), {"a": struck})
    assert refused.value.retryable and refused.value.code == "no_capacity"
    assert all(part in refused.value.message for part in said), refused.value.message
    assert "hostbox stop" not in refused.value.message
    struck.strike.assert_not_called()
    assert capsys.readouterr().out == ""


def test_isolation_counts_the_crowd_of_row_7():
    lonely = dataclasses.replace(attack(7, Report({})), needs_crowd=True)
    need = crowd(client(1000)) + 3
    with pytest.raises(HostboxError, match=f"up to {need} machines at once"):
        isolated(client(1000, held=998), {"cpu": lonely})


def test_isolation_runs_beside_machines_that_leave_room():
    assert isolated(client(held=5), {"a": attack(1, Report({}))})["ready"]


def test_isolation_with_every_row_skipped_is_not_ready():
    found = contained(client(), {"open": attack(4, needs_disk_limit=True)}, ScriptedLab)
    assert (found["ready"], found["verdict"]) == (False, "unproven")
    assert "row 4, attack 4: this install has no disk_pool" in found["summary"]


def test_isolation_names_an_unproven_row_and_why_beside_the_verdict(capsys):
    moved = attack(8, Report({}, unproven="unproven on this disk: it moved"))
    found = isolated(client(), {"held": attack(1, Report({})), "io": moved})
    assert (found["ready"], found["verdict"]) == (False, "unproven")
    said = capsys.readouterr().out.splitlines()
    assert "Not ready, and no row failed: a row not shown here is not a pass." in said
    assert "row 8, attack 8: unproven on this disk: it moved" in said


def test_isolation_is_ready_only_when_every_row_held():
    rows = {"a": attack(1, Report({})), "b": attack(2, Report({}))}
    found = contained(client(), rows, ScriptedLab)
    assert (found["ready"], found["verdict"]) == (True, "ready")
    assert found["summary"].endswith("Ready: every row this install runs held.")


@pytest.mark.parametrize(
    "verdict, code", [("ready", 0), ("failed", 1), ("unproven", 6)]
)
def test_isolation_exits_by_its_verdict(monkeypatch, capsys, verdict, code):
    found = {"rows": [], "ready": verdict == "ready", "verdict": verdict, "summary": ""}
    host = client()
    monkeypatch.setattr(doctor, "reach", lambda _: contextlib.nullcontext(host))
    monkeypatch.setattr(doctor, "contained", lambda *_: found)
    assert doctor.run(None, Namespace(isolation=True, json=True)) == code
    assert json.loads(capsys.readouterr().out)["verdict"] == verdict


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


def test_doctor_warns_when_the_engine_reported_a_prune_and_says_what_it_can_take(
    monkeypatch, capsys
):
    docker = {"runtime": {"kind": "docker"}, "capabilities": {"diskLimit": True}}
    bare = docker | {"capabilities": {"diskLimit": False}}
    for pool, host, verdict, said_it in (
        ({"prunesSeen": 2}, docker, "warn", "reported 2 prunes"),
        ({"prunesSeen": 2}, bare, "warn", "Disks and snapshots, and each template"),
        ({"prunesSeen": 0}, bare, None, None),
        ({"prunesSeen": 0}, docker, None, None),
        ({}, {"runtime": {"kind": "firecracker"}}, None, None),
    ):
        answers = {"/v1/pool": pool, "/v1/host": host}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        rows = [f for f in found if f["check"] == "Prunes"]
        assert [r["verdict"] for r in rows] == ([verdict] if verdict else [])
        if rows:
            assert said_it in rows[0]["said"]
            assert "prune --filter label!=hostbox.hold" in rows[0]["said"]


def test_doctor_counts_missing_snapshots_and_says_to_delete_them(monkeypatch, capsys):
    listed = [{"name": n, "state": s} for n, s in (("a", "missing"), ("b", "ready"))]
    for snapshots, said_it in ((listed, "1 snapshot is missing"), (listed * 2, "2")):
        answers = {"/v1/snapshots": {"snapshots": snapshots}}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        row = next(f for f in found if f["check"] == "Snapshots")
        assert row["verdict"] == "warn" and said_it in row["said"]
        assert "missing snapshots: a" in row["said"]
        assert "snapshot rm" not in row["said"]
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


def test_isolation_prints_an_unproven_row_as_unproven_and_never_held():
    moved = attack(8, Report({}, unproven="unproven on this disk"), held=False)
    row = contained(client(), {"io": moved}, ScriptedLab)["rows"][0]
    assert (row["verdict"], row["said"]) == ("unproven", "unproven on this disk")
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


def test_doctor_names_snapshots_outside_the_pool_and_what_to_do(monkeypatch, capsys):
    def said(outside):
        answers = {"/v1/pool": outside and {"outsidePool": outside}}
        monkeypatch.setattr(doctor, "answer", lambda box, path: answers.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        return [f["said"] for f in found if f["check"] == "Outside pool"]

    failed = [
        {"id": f"sn_{n}", "name": f"s{n}", "nextTryAt": f"2026-11-20T1{n}:00:00Z",
         "reasonCode": "no_room", "reason": "it takes 9 bytes, and 0 are free"}
        for n in range(6)
    ] + [{"id": "sn_6", "name": "s6", "nextTryAt": "2026-11-20T16:00:00Z",
          "reasonCode": "not_own_volume"}]  # fmt: skip
    (row,) = said({"snapshots": 8, "failed": failed})
    assert "8 snapshots" in row and "1 waits to move" in row and "s4: it" in row
    assert "s5" not in row and "and 2 more" in row and "docker volume inspect" in row
    assert "2026-11-20T10:00:00Z" in row and "Free space in the pool" in row
    assert said({"snapshots": 0, "failed": []}) == said(None) == []


def test_doctor_notes_the_holders_an_older_release_left(monkeypatch, capsys):
    names = [f"hostbox-hold-dev-{n:012x}" for n in range(7)]
    for older, row in (({"count": 7, "names": names}, True), ({"count": 0}, False)):
        answers = {"/v1/pool": {"olderHolders": older}}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        rows = [f for f in found if f["check"] == "Older holders"]
        assert bool(rows) is row
    said = doctor.older_holders_said({"count": 7, "names": names})
    assert said.startswith("7 holders an older release made pin their images")
    assert all(n in said for n in names[:5]) and names[5] not in said
    assert "and 2 more" in said and "safe to leave" in said
    assert "docker rm" not in said and "Check ownership" in said


def test_doctor_warns_of_machines_whose_guest_agent_predates_the_release(
    monkeypatch, capsys
):
    lacks = [["clock", "reseed"]] * 2 + [["clock"]] * 5
    old = [{"id": f"m_{n}", "name": f"m{n}", "lacks": x} for n, x in enumerate(lacks)]
    for found, row in (({"count": 7, "machines": old}, True), ({"count": 0}, False)):
        answers = {"/v1/pool": {"oldAgents": found}}
        monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
        doctor.run(None, Namespace(isolation=False, json=True))
        found = json.loads(capsys.readouterr().out)["findings"]
        rows = [f for f in found if f["check"] == "Guest agents"]
        assert [r["verdict"] for r in rows] == ["warn"] * row
    said = doctor.old_agents_said({"count": 7, "machines": old})
    assert said.startswith("7 machines run a guest agent from before this release")
    assert all(m["name"] in said for m in old[:5]) and "m5" not in said
    assert "and 2 more" in said and "clock stays behind" in said
    assert "the kernel of m0, m1 gets no fresh random bytes" in said
    assert "stop and start keeps the agent" in said
    assert "hostbox template build" in said and "Templates" in said
    clock_only = doctor.old_agents_said({"count": 1, "machines": old[2:3]})
    assert clock_only.startswith("1 machine runs") and "random" not in clock_only
    assert doctor.old_agents_said({"count": 2}).startswith("2 machines run")


@pytest.mark.parametrize(("found", "verdict", "says"), [
    ({"host": "never", "machines": []}, "warn",
     ["set to never", "4 KiB pages", "minutes",
      "echo madvise > /sys/kernel/mm/transparent_hugepage/enabled"]),
    ({"host": "madvise", "machines": [
        {"name": "a", "hugeMiB": 500, "rssMiB": 510},
        {"name": "b", "hugeMiB": 0, "rssMiB": 256},
    ]}, "note", ["1 machine has less than half", "b (0 of 256 MiB)",
                 "resumed on a host with no /dev/userfaultfd", "stopped and started"]),
    ({"host": "madvise", "machines": [{"name": "a", "hugeMiB": 500, "rssMiB": 510}]},
     "ok", ["madvise", "500 of the 510 MiB"]),
    ({"host": "always"}, "ok", ["always", "at their start"]),
    ({"host": None, "machines": []}, None, []),
    (None, None, []),
])  # fmt: skip
def test_doctor_says_whether_guest_memory_is_on_huge_pages(
    monkeypatch, capsys, found, verdict, says
):
    answers = {"/v1/pool": {"hugePages": found}}
    monkeypatch.setattr(doctor, "answer", lambda box, path, a=answers: a.get(path))
    doctor.run(None, Namespace(isolation=False, json=True))
    rows = [f for f in json.loads(capsys.readouterr().out)["findings"]
            if f["check"] == "Huge pages"]  # fmt: skip
    assert [r["verdict"] for r in rows] == [verdict] * bool(verdict)
    assert all(s in rows[0]["said"] for s in says), rows
