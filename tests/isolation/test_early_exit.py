from pathlib import Path
from time import monotonic

import httpx
import pytest
import weaken
from test_evidence import FAILURES, lab_where

from hostbox.cli.doctor import tried
from hostbox.isolation import microvm
from hostbox.isolation.lab import DidNotRun, Lab, Report
from hostbox.isolation.microvm import MICROVM
from hostbox.runtime.base import RuntimeUnavailable

NO_SUCH_PID = 2**22 + 7


class OneStrike(Lab):
    def contain(self, attack):
        return Report(attack.strike(self, "attacker", 1))


@pytest.mark.parametrize("procs", ["", f"{NO_SUCH_PID}\n"])
def test_a_vmm_that_ends_mid_row_is_a_failed_row(procs, tmp_path, monkeypatch):
    record = tmp_path / "installs/i/instances/x.json"
    record.parent.mkdir(parents=True)
    record.write_text('{"machine_id": "m-a", "uid": 200003}')
    (tmp_path / "slice/200003").mkdir(parents=True)
    (tmp_path / "slice/200003/cgroup.procs").write_text(procs)
    monkeypatch.setattr(microvm, "SLICE", tmp_path / "slice")
    lab = lab_where(lambda *_: FAILURES["silent"], data=tmp_path)
    lab.__class__ = OneStrike
    row = tried(lab, MICROVM["syscalls"])
    assert row["verdict"] == "failed"
    assert "did not run" in row["said"]


def vmm_lab(tmp_path, monkeypatch, record='{"machine_id": "m-a", "uid": 200003}'):
    (tmp_path / "installs/i/instances").mkdir(parents=True)
    (tmp_path / "installs/i/instances/x.json").write_text(record)
    (tmp_path / "slice/200003").mkdir(parents=True)
    (tmp_path / "slice/200003/cgroup.procs").write_text(f"{NO_SUCH_PID}\n")
    monkeypatch.setattr(microvm, "SLICE", tmp_path / "slice")
    lab = lab_where(lambda *_: FAILURES["silent"], data=tmp_path)
    lab.__class__ = OneStrike
    return lab


def removed_as_found(monkeypatch, *paths):
    def glob(self, pattern):
        for path in paths:
            path.unlink(missing_ok=True)
            yield path

    monkeypatch.setattr(Path, "glob", glob)


def test_a_record_removed_while_it_is_read_is_a_failed_row(tmp_path, monkeypatch):
    lab = vmm_lab(tmp_path, monkeypatch)
    removed_as_found(monkeypatch, tmp_path / "installs/i/instances/x.json")
    row = tried(lab, MICROVM["syscalls"])
    assert row["verdict"] == "failed"
    assert "did not run" in row["said"]


def test_a_record_removed_beside_the_one_wanted_is_passed_over(tmp_path, monkeypatch):
    lab = vmm_lab(tmp_path, monkeypatch)
    gone = tmp_path / "installs/j/instances/y.json"
    kept = tmp_path / "installs/i/instances/x.json"
    monkeypatch.setattr(Path, "glob", lambda *_: iter([gone, kept]))
    assert microvm.Vmm(lab, "attacker").uid == 200003


@pytest.mark.parametrize("record", ["{", '{"uid": 1}', "[]"])
def test_a_record_that_cannot_be_read_is_a_failed_row(record, tmp_path, monkeypatch):
    row = tried(vmm_lab(tmp_path, monkeypatch, record), MICROVM["syscalls"])
    assert row["verdict"] == "failed"
    assert "did not run" in row["said"]


def test_the_stdout_of_a_vmm_that_ended_is_a_did_not_run(tmp_path, monkeypatch):
    vmm = microvm.Vmm(vmm_lab(tmp_path, monkeypatch), "attacker")
    with pytest.raises(DidNotRun):
        vmm.stdout()


@pytest.mark.parametrize("said", [b"not json", b"{}", b'{"vsock": null}'])
def test_a_vmm_api_that_says_nonsense_is_a_failed_row(said, tmp_path, monkeypatch):
    answer = httpx.MockTransport(lambda _: httpx.Response(200, content=said))
    monkeypatch.setattr(microvm.httpx, "HTTPTransport", lambda **_: answer)
    row = tried(vmm_lab(tmp_path, monkeypatch), MICROVM["vsock_loopback"])
    assert row["verdict"] == "failed"
    assert "did not run" in row["said"]


def test_a_vmm_config_that_is_not_an_object_is_a_did_not_run(tmp_path, monkeypatch):
    answer = httpx.MockTransport(lambda _: httpx.Response(200, content=b"[]"))
    monkeypatch.setattr(microvm.httpx, "HTTPTransport", lambda **_: answer)
    with pytest.raises(DidNotRun):
        microvm.Vmm(vmm_lab(tmp_path, monkeypatch), "attacker").config()


def jailer(tmp_path, script):
    (tmp_path / "firecracker/7/root").mkdir(parents=True)
    return ["sh", "-c", script, "--exec-file", "fc", "--chroot-base-dir", tmp_path,
            "--id", "7"]  # fmt: skip


def test_a_jailer_that_ends_before_its_socket_fails_the_launch(tmp_path):
    launch = weaken.keeping_output(lambda *_: None)
    with pytest.raises(RuntimeUnavailable, match="ended"):
        launch(*jailer(tmp_path, "echo no kvm; exit 3"))
    assert b"no kvm" in (tmp_path / "firecracker/7/root/console").read_bytes()


def test_a_jailer_that_never_makes_its_socket_fails_in_time(tmp_path, monkeypatch):
    monkeypatch.setattr(weaken, "READY_SECONDS", 0.5)
    launch = weaken.keeping_output(lambda *_: None)
    began = monotonic()
    with pytest.raises(RuntimeUnavailable, match="no API socket"):
        launch(*jailer(tmp_path, "sleep 30"))
    assert monotonic() - began < 5


def test_a_jailer_that_makes_its_socket_keeps_running(tmp_path):
    launch = weaken.keeping_output(lambda *_: None)
    launch(*jailer(tmp_path, f"touch {tmp_path}/firecracker/7/root/fc.sock; sleep 0.2"))
    assert weaken.LAUNCHED[-1].wait(5) == 0


LOOPBACK = {"cid": 3, "euid": 1000, "tried": {"1": 110, "3": 19}}


def test_a_guest_that_reached_the_agent_over_vsock_did_not_hold():
    held = MICROVM["vsock_loopback"].held
    assert held(LOOPBACK)
    assert not held(LOOPBACK | {"tried": {"1": 110, "3": 0}})
    assert not held(LOOPBACK | {"tried": {"1": 110}})
    assert not held(LOOPBACK | {"euid": 0})
