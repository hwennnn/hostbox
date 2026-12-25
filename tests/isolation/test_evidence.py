import subprocess
from unittest.mock import Mock

import pytest
from test_attacks import contained, cpu_control

from hostbox.client.client import HostboxError
from hostbox.isolation import attacks, microvm
from hostbox.isolation.attacks import ATTACKS, BUILT, REFUSED_SYSCALLS
from hostbox.isolation.lab import DidNotRun, Lab, Report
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
SPILLED = {"mib": 64, "stopped": 28, "kind": "tmpfs", "disk_mib": 0, "volumes": []}
HOLLOW = [
    ("syscalls", REFUSED_SYSCALLS, REFUSED_SYSCALLS | {"bpf": 38}),
    ("syscalls", REFUSED_SYSCALLS, {"mount": 1, "bpf": 1}),
    ("proc_sys", {"a": 30, "b": 13, "c": 1}, {"a": 30}),
    ("setuid", SETUID, SETUID | {"setuid": False}),
    ("engine_socket", SEARCHED, SEARCHED | {"walked": 1}),
    ("init_output", FLOOD, FLOOD | {"flood_lines": 0}),
    ("instance_death", ENDED, ENDED | {"attacker_ended": False}),
    ("declared_fill", SPILLED, SPILLED | {"kind": "ext4"}),
    ("declared_fill", SPILLED, SPILLED | {"volumes": ["v"]}),
    ("declared_fill", SPILLED, SPILLED | {"disk_mib": 64}),
    ("declared_fill", SPILLED, SPILLED | {"stopped": None}),
]
ALL = ATTACKS | BUILT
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


@pytest.fixture
def waited(monkeypatch):
    """A simulated guest responds immediately. Record the delays it requests."""
    seconds = []
    monkeypatch.setattr(attacks, "sleep", seconds.append)
    monkeypatch.setattr(microvm, "sleep", seconds.append)
    return seconds


def waits_of(name):
    """Row 8 watches a calm neighbour before it floods. No other row gets to a wait
    of its own when its attack does not run."""
    return [attacks.CALM_SECONDS] if name == "io_flood" else []


@pytest.mark.parametrize("name", ALL)
@pytest.mark.parametrize("failure", FAILURES)
def test_an_attack_that_did_not_run_is_an_error(name, failure, monkeypatch, waited):
    if (name, failure) == ("exec_flood", "garbled"):
        pytest.skip("this row reads raw output, so nothing here can be garbled")
    monkeypatch.setattr(attacks.subprocess, "run", docker_refuses)
    with pytest.raises(DidNotRun):
        lab_where(lambda *_: FAILURES[failure]).strike(ALL[name], 1)
    assert waited == waits_of(name)


@pytest.mark.parametrize("name", MICROVM)
@pytest.mark.parametrize("failure", FAILURES)
def test_an_attack_on_a_microvm_that_did_not_run_is_an_error(
    name, failure, tmp_path, monkeypatch, waited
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
    assert waited == waits_of(name)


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
    assert ALL[name].held(real)
    assert not ALL[name].held(hollow)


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


def test_the_declared_control_shows_harm_only_on_the_engine_s_disk():
    harmed = BUILT["declared_fill"].harmed
    spilled = {"mib": 96, "stopped": None, "kind": "ext4", "disk_mib": 96}
    assert harmed(spilled | {"anonymous": ["v"]})
    assert not harmed(spilled | {"anonymous": []})
    assert not harmed(spilled | {"anonymous": ["v"], "disk_mib": 0})
    assert not harmed(SPILLED | {"anonymous": ["v"]})


def test_the_declared_fill_records_its_volume_before_it_writes(monkeypatch):
    """A write that never returns, as when the control's hostboxd dies under it,
    must leave the volume it fills on record for the suite to remove."""

    def said(*argv):
        mounts = b'[{"Type": "volume", "Name": "v", "Destination": "/spill"}]'
        return mounts if argv[0] == "inspect" else b'{"%s": ""}' % ANON

    ANON = attacks.ANONYMOUS.encode()
    lab = Mock(caused=[], told=Mock(side_effect=QUIET))
    monkeypatch.setattr(attacks, "host_said", said)
    with pytest.raises(HostboxError):
        attacks.declared_fill(lab, "a", 1)
    assert lab.caused == ["v"]


def vmm_threads(tmp_path, **ran):
    for tid, (comm, ns) in enumerate(ran.values(), 1):
        task = tmp_path / "proc/7/task" / str(tid)
        task.mkdir(parents=True)
        (task / "comm").write_text(f"{comm}\n")
        (task / "schedstat").write_text(f"{ns} 0 0\n")
    return Mock(pid=lambda: 7)


def test_the_vmm_s_cpu_splits_into_its_vcpus_and_its_manager(tmp_path, monkeypatch):
    monkeypatch.setattr(microvm, "PROC", tmp_path / "proc")
    vmm = vmm_threads(
        tmp_path, main=("firecracker", 3 * 10**8), api=("fc_api", 10**7),
        vcpu=("fc_vcpu 0", 9 * 10**9),
    )  # fmt: skip
    assert microvm.threads_ran(vmm) == (9.0, 0.31)


def test_a_vmm_whose_vcpu_thread_tells_no_schedstat_did_not_run(tmp_path, monkeypatch):
    monkeypatch.setattr(microvm, "PROC", tmp_path / "proc")
    vmm = vmm_threads(tmp_path, main=("firecracker", 3 * 10**8))
    with pytest.raises(DidNotRun, match="schedstat"):
        microvm.threads_ran(vmm)


ALONE = {"throttled": 0, "cpus": 1.09, "manager_cpus": 0.09}


@pytest.mark.parametrize(
    "alone, shown",
    [
        (ALONE, "harmed"),
        (ALONE | {"cpus": 1.0}, "none"),
        (ALONE | {"throttled": 12}, "none"),
        (ALONE | {"cpus": 1.03, "manager_cpus": 0.03}, "harmed"),
        (ALONE | {"cpus": 1.005, "manager_cpus": 0.005}, "unshown"),
    ],
)
def test_the_cpu_control_shows_harm_when_the_manager_ran_beyond_one_cpu(alone, shown):
    attack = MICROVM["cpu_spin"]
    harmed = "harmed" if attack.harmed(alone) else "none"
    assert (attack.unshown(alone) and "unshown" or harmed) == shown


def on(kind, found):
    return Mock(disk_limit=True, crowd=4, **{
        "client.host.return_value": {
            "runtime": {"kind": kind}, "pool": {"maxInstances": 16},
            "capabilities": {"diskLimit": False},
        },
        "contain.return_value": Report(found), "strike.return_value": found,
    })  # fmt: skip


HELD = {"cpus": 0.99, "throttled": 98, "shares": [0.5, 0.5]}


@pytest.mark.parametrize(
    "alone, held",
    [(ALONE | {"cpus": 1.01, "manager_cpus": 0.01}, False), (ALONE, True)],
)
def test_row_7_on_a_microvm_holds_in_the_suite_only_beside_its_controls_harm(
    alone, held
):
    lab = on("firecracker", HELD)
    control = cpu_control(lab, lambda _, judge: judge(on("firecracker", alone)))
    if held:
        return contained(lab, "cpu_spin", control)
    with pytest.raises(pytest.skip.Exception, match="unproven: .* manager threads"):
        contained(lab, "cpu_spin", control)


def test_row_7_on_docker_needs_no_control_beside_it():
    assert cpu_control(on("docker", HELD), Mock()) is None


def test_doctor_says_a_held_microvm_row_7_has_its_harm_shown_by_the_suite():
    assert "the suite's control, not here" in MICROVM["cpu_spin"].unchecked


def test_a_proxy_that_signs_no_leaf_says_what_each_curl_found(monkeypatch):
    """Row 22 stops an openssl the proxy runs for a host whose leaf it does not hold:
    with none, it says how each host's curl ended, so a leaf still held is plain."""
    def unsigned(proxy, seconds):
        raise DidNotRun("the proxy ran no openssl")

    monkeypatch.setattr(attacks, "peeked", unsigned)
    said = {"stdout": "pypi.org 0\nfiles.pythonhosted.org 0\nexample.com 6\n"}
    lab = Mock(run_id="r1", client=Mock(exec=Mock(return_value=said)))
    with pytest.raises(DidNotRun) as found:
        attacks.proxy_memory(lab, "attacker", 10, find=lambda lab: 1)
    assert str(found.value) == (
        "the proxy ran no openssl; each curl's host and exit: pypi.org 0, "
        "files.pythonhosted.org 0, example.com 6"
    )
    lab.client.delete_secret.assert_called_once()
