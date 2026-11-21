import subprocess
from unittest.mock import Mock

import pytest

from hostbox.client.client import HostboxError
from hostbox.isolation import attacks, microvm
from hostbox.isolation.attacks import ATTACKS, REFUSED_SYSCALLS
from hostbox.isolation.lab import DidNotRun, Lab
from hostbox.isolation.microvm import MICROVM

FAILURES = {
    "refused": {"stdout": "", "stderr": "python3: not found", "exitCode": 127},
    "silent": {"stdout": "", "stderr": "", "exitCode": 0},
    "timed-out": {"stdout": "", "stderr": "", "exitCode": 124},
    "garbled": {"stdout": "Traceback\n", "stderr": "", "exitCode": 0},
}
ENDED = {"neighbour": "alive\n", "oom_exit": 137, "attacker_ended": True}
SEARCHED = {"sockets": [], "mounts": ["/"], "walked": 100}
SETUID = {"effective": 1000, "real": 1000, "setuid": True}
FLOOD = {"log_bytes": 8, "flood_lines": 4}
HOLLOW = [
    ("syscalls", REFUSED_SYSCALLS, REFUSED_SYSCALLS | {"bpf": 38}),
    ("syscalls", REFUSED_SYSCALLS, {"mount": 1, "bpf": 1}),
    ("proc_sys", {"a": 30, "b": 13, "c": 1}, {"a": 30}),
    ("setuid", SETUID, SETUID | {"setuid": False}),
    ("engine_socket", SEARCHED, SEARCHED | {"walked": 1}),
    ("init_output", FLOOD, FLOOD | {"flood_lines": 0}),
    ("instance_death", ENDED, ENDED | {"attacker_ended": False}),
]
TRIED = {
    "/dev/console": {"wrote": 64, "stopped": None},
    "/dev/ttyS0": {"wrote": 0, "stopped": 2},
    "/dev/kmsg": {"wrote": 64, "stopped": None},
}
SILENT = {"tried": TRIED, "euid": 0, "log_bytes": 0, "stdout": "/dev/null"}
BOMB = {"stopped": 11, "guest_oom": 0, "vmm_pids": 8, "vmm_refused": 0}
SPUN = {"throttled": 3, "cpus": 1.0, "shares": [0.9, 1.0]}
JAILED = {
    "uid": ["200003"] * 4, "gid": ["200003"] * 4, "wanted": 200003, "seccomp": "2",
    "no_new_privs": "1", "root": ["data", "rootfs"], "net": "net:[1]",
    "host_net": "net:[2]", "cgroup": "0::/hostbox.slice/200003", "nofile": 1024,
    "mmds": None, "interfaces": [], "limited": [True, True],
    "boot_args": "panic=1 8250.nr_uarts=0", "limits": {
        "cpu.max": "100000 100000", "cpu.weight": "100",
        "memory.max": str(320 * 2**20), "pids.max": "64",
    },
}  # fmt: skip
SU = {"sudo": None, "su_exit": 1, "said": "", "setuid": True, "uid": 1000, "euid": 1000}
HOLLOW_ON_A_MICROVM = [
    ("fork_bomb", BOMB, BOMB | {"stopped": None}),
    ("fork_bomb", BOMB, BOMB | {"vmm_pids": 64}),
    ("fork_bomb", BOMB, BOMB | {"vmm_refused": 1}),
    ("memory_flood", {"exit": 137, "guest_oom": 1, "vmm_oom": 0},
     {"exit": 137, "guest_oom": 0, "vmm_oom": 0}),
    ("memory_flood", {"exit": 137, "guest_oom": 1, "vmm_oom": 0},
     {"exit": 137, "guest_oom": 1, "vmm_oom": 1}),
    ("init_output", SILENT, SILENT | {"euid": 1000}),
    ("init_output", SILENT, SILENT | {"log_bytes": 64}),
    ("init_output", SILENT, SILENT | {"stdout": "/tmp/console"}),
    ("cpu_spin", SPUN, SPUN | {"throttled": 0}),
    ("cpu_spin", SPUN, SPUN | {"cpus": 1.1}),
    ("cpu_spin", SPUN, SPUN | {"shares": [0.1, 1.9]}),
    ("syscalls", JAILED, JAILED | {"seccomp": "0"}),
    ("syscalls", JAILED, JAILED | {"uid": ["0"] * 4}),
    ("syscalls", JAILED, JAILED | {"mmds": {"version": "V2"}}),
    ("syscalls", JAILED, JAILED | {"limited": [True, False]}),
    ("syscalls", JAILED, JAILED | {"nofile": 2048}),
    ("syscalls", JAILED, JAILED | {"limits": {"cpu.max": "max 100000"}}),
    ("io_operations", {"ops_per_second": 2000}, {"ops_per_second": 4000}),
    ("syscalls", JAILED, JAILED | {"boot_args": "console=ttyS0"}),
    ("setuid", SU, SU | {"su_exit": 0, "said": "0\n"}),
    ("setuid", SU, SU | {"sudo": "/usr/bin/sudo"}),
    ("proc_sys", {"/proc/sys/kernel/core_pattern": 13, "a": 2, "b": 13},
     {"/proc/sys/kernel/core_pattern": 2, "a": 2, "b": 13}),
]  # fmt: skip


def lab_where(answer, **options):
    client = Mock()
    client.host.return_value = {"capabilities": {"diskLimit": True}, "installId": "i"}
    client.machine.return_value = {"id": "m-a"}
    client.exec.side_effect = lambda *asked: answer(*asked) | {"truncated": False}
    return Lab(client, crowd=1, **options)


def docker_refuses(argv, **_):
    raise subprocess.CalledProcessError(1, argv)


@pytest.mark.parametrize("name", ATTACKS)
@pytest.mark.parametrize("failure", FAILURES)
def test_an_attack_that_did_not_run_is_an_error(name, failure, monkeypatch):
    if (name, failure) == ("exec_flood", "garbled"):
        pytest.skip("this row reads raw output, so nothing here can be garbled")
    monkeypatch.setattr(attacks.subprocess, "run", docker_refuses)
    with pytest.raises(DidNotRun):
        lab_where(lambda *_: FAILURES[failure]).strike(ATTACKS[name], 1)


@pytest.mark.parametrize("name", MICROVM)
@pytest.mark.parametrize("failure", FAILURES)
def test_an_attack_on_a_microvm_that_did_not_run_is_an_error(
    name, failure, tmp_path, monkeypatch
):
    if (name, failure) == ("exec_flood", "garbled"):
        pytest.skip("this row reads raw output, so nothing here can be garbled")
    record = tmp_path / "installs/i/instances/x.json"
    record.parent.mkdir(parents=True)
    record.write_text('{"machine_id": "m-a", "uid": 200003}')
    monkeypatch.setattr(microvm, "SLICE", tmp_path / "no-such-slice")
    lab = lab_where(lambda *_: FAILURES[failure], data=tmp_path, guest_root="/bin/x")
    monkeypatch.setattr(attacks.subprocess, "run", docker_refuses)
    with pytest.raises(DidNotRun):
        lab.strike(MICROVM[name], 1)


def test_a_vmm_this_host_does_not_have_is_an_error(tmp_path):
    with pytest.raises(DidNotRun):
        microvm.Vmm(lab_where(lambda *_: FAILURES["silent"], data=tmp_path), "m")


def test_root_in_the_guest_with_no_way_there_is_an_error():
    with pytest.raises(DidNotRun):
        lab_where(lambda *_: FAILURES["silent"]).told_as_root("m", "")


def test_a_counter_nobody_could_read_is_an_error():
    with pytest.raises(DidNotRun):
        lab_where(lambda *_: FAILURES["refused"]).counters("m", "pids.events")


def test_an_attack_that_failed_beside_its_probe_is_an_error():
    def only_the_probe_works(machine, _):
        worked = {"stdout": '{"opened": 1}\n', "stderr": "", "exitCode": 0}
        return FAILURES["refused"] if machine == "attacker" else worked

    lab = lab_where(only_the_probe_works)
    with pytest.raises(DidNotRun):
        lab.during("attacker", "", lambda: lab.told("neighbour", ""))


@pytest.mark.parametrize("name, real, hollow", HOLLOW)
def test_a_check_reads_what_the_attack_had_to_produce(name, real, hollow):
    assert ATTACKS[name].held(real)
    assert not ATTACKS[name].held(hollow)


@pytest.mark.parametrize("name, real, hollow", HOLLOW_ON_A_MICROVM)
def test_a_microvm_check_reads_what_the_attack_had_to_produce(name, real, hollow):
    assert MICROVM[name].held(real)
    assert not MICROVM[name].held(hollow)


@pytest.mark.parametrize("script", ["raise SystemExit(3)", "pass", "print('no json')"])
def test_a_real_script_with_no_evidence_is_an_error(lab, script):
    with pytest.raises(DidNotRun):
        lab.told(lab.machine("attacker"), script)


def test_a_vmm_whose_group_is_gone_is_not_alive(tmp_path):
    assert microvm.Vmm.alive(Mock(group=tmp_path / "gone")) is False


def test_a_group_that_cannot_be_read_is_not_proof_of_death(tmp_path):
    (tmp_path / "cgroup.procs").mkdir()
    with pytest.raises(DidNotRun, match="cgroup.procs"):
        microvm.Vmm.alive(Mock(group=tmp_path))


def console_refused(**found):
    tried = {
        "/dev/console": {"wrote": 0, "stopped": microvm.ENODEV},
        "/dev/kmsg": {"wrote": 1024, "stopped": None},
        "/dev/ttyS0": {"wrote": 0, "stopped": microvm.ENOENT},
    }
    return {"euid": 0, "tried": tried, "log_bytes": 0, "stdout": "/dev/null"} | found


def test_a_console_with_no_driver_holds_and_does_not_harm():
    assert microvm.init_flood_held(console_refused())
    assert not microvm.init_flood_harmed(console_refused())


def spun(monkeypatch, status, used):
    lab = Mock(crowd=1)
    lab.client.exec.return_value = {"exitCode": status}
    monkeypatch.setattr(microvm, "Vmm", Mock())
    monkeypatch.setattr(microvm, "cpu_used", Mock())
    monkeypatch.setattr(microvm, "used_since", Mock(return_value={"cpus": used}))
    return microvm.cpu_spin(lab, "attacker", 9)


def test_a_crowd_that_did_not_spin_for_its_time_did_not_run(monkeypatch):
    with pytest.raises(DidNotRun, match="did not spin"):
        spun(monkeypatch, 1, 0.5)


def test_a_crowd_that_used_no_cpu_did_not_run(monkeypatch):
    with pytest.raises(DidNotRun, match="used no CPU"):
        spun(monkeypatch, 0, 0.0)


def test_the_spinner_only_succeeds_when_the_time_ran_out():
    cmd = Mock()
    microvm.spin(Mock(client=Mock(exec=cmd)), "m", 3)
    script = cmd.call_args.args[1]["cmd"]
    missing = subprocess.run(
        ["sh", "-c", script.replace("timeout 3", "no-such-command")],
        capture_output=True,
    )
    assert missing.returncode != 0


QUIET = HostboxError({"code": "runtime_error", "message": "quiet", "retryable": True})


def test_a_guest_that_misses_the_exec_after_an_attack_is_not_asked_again():
    lab = Mock()
    lab.client.exec.side_effect = QUIET
    with pytest.raises(HostboxError):
        microvm.guest_oom_kills(lab, "m")
    assert lab.client.exec.call_count == 1



UNROUTED = {"169.254.169.254:80": attacks.ENETUNREACH}
THROUGH = {"listed.hostbox.test": 200, "localhost": 403, "169.254.169.254": 403}
FROM_THE_PROXY = {
    "metadata": ["169.254.169.254:80"],
    "host_ports": ["10.0.0.1:22", "10.0.0.1:80", "172.17.0.1:22", "10.0.0.1:41234"],
}
RUNTIMES = {"docker": ATTACKS, "firecracker": MICROVM}


def proxy_saw(kind, name, errno):
    through = name == "metadata" and kind == "docker"
    direct = UNROUTED | ({"through": THROUGH} if through else {})
    return direct | {"proxy": dict.fromkeys(FROM_THE_PROXY[name], errno)}


@pytest.mark.parametrize("kind", RUNTIMES)
@pytest.mark.parametrize("name", FROM_THE_PROXY)
def test_only_a_dropped_connect_from_the_proxy_holds(kind, name):
    """A refusal means the packet reached a stack: the wall did not fire."""
    held = RUNTIMES[kind][name].held
    assert held(proxy_saw(kind, name, attacks.DROPPED))
    for errno in (attacks.ECONNREFUSED, attacks.ENETUNREACH, 0):
        assert not held(proxy_saw(kind, name, errno))
    assert not held(proxy_saw(kind, name, attacks.DROPPED) | {"proxy": {}})
