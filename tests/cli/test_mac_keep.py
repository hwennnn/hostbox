import os
import plistlib
import socket
import subprocess
import sys
from argparse import Namespace
from contextlib import suppress
from functools import partial
from threading import Thread

import pytest
from cli_rig import CLOSED, unsleeping
from mcp_agent import Agent
from test_mac_install import RUNNING, Lima, saved_in_lima

from hostbox.cli import keep, mac
from hostbox.cli.parser import build
from hostbox.host import mac as vm
from hostbox.host.box import Failed

STOP = ("limactl", "stop", "hostbox")
SHELL = ("limactl", "shell", "--workdir", "/", "hostbox")
OFF = (*SHELL, "sudo", "systemctl", "poweroff")
START = ("limactl", "start", "--tty=false", "hostbox")


class Launchd(Lima):
    loaded, holding, lsof = False, "41062\n", "lsof -t disk failed: "

    def __call__(self, argv, heard=None):
        match tuple(argv):
            case ("launchctl", "print", _) if not self.loaded:
                raise Failed("launchctl print failed")
            case ("lsof", *_) if not self.holding:
                raise Failed(self.lsof)
            case ("launchctl", "bootstrap" | "bootout" as verb, *_):
                self.loaded = verb == "bootstrap"
            case ("lsof", *_):
                return super().__call__(argv) + self.holding
        return super().__call__(argv)

    def acted(self):
        return [call for call in self.calls if call[:2] in {STOP[:2], START[:2]}]


@pytest.fixture
def launchd(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved_in_lima(tmp_path)
    return Launchd(tmp_path)


def verb(argv, launchd, healthy=True):
    run = getattr(mac, argv[1] if argv[0] == "host" else argv[0])
    given = {"ready": lambda: None, "healthy": lambda: healthy} if run is mac.up else {}
    return run(None, build().parse_args(argv), run=launchd, **given)


def test_up_at_login_adds_a_login_item_with_no_secret_and_loads_it(launchd, capsys):
    assert verb(["up", "--at-login"], launchd) == 0
    item = plistlib.loads(keep.plist().read_bytes())
    assert item["ProgramArguments"][1:] == ["-I", "-m", "hostbox.cli.keep"]
    assert item["RunAtLoad"] and item["KeepAlive"] and "UserName" not in item
    assert b"hba_" not in keep.plist().read_bytes() and launchd.loaded
    assert launchd.calls[-1][:3] == ("launchctl", "bootstrap", keep.DOMAIN)
    assert "hostbox down --at-login" in capsys.readouterr().out


def test_down_unloads_the_login_item_until_up_or_the_next_login(launchd, capsys):
    verb(["up", "--at-login"], launchd)
    assert verb(["down"], launchd) == 0
    out = launchd.calls.index(("launchctl", "bootout", keep.JOB))
    assert out < launchd.calls.index(OFF) and STOP not in launchd.calls
    assert keep.plist().exists() and not launchd.loaded
    assert "next login" in capsys.readouterr().out
    verb(["up"], launchd)
    assert launchd.loaded
    assert verb(["down", "--at-login"], launchd) == 0
    assert not keep.plist().exists() and not launchd.loaded


def test_down_of_a_developer_hostboxd_stops_the_keeper_too(launchd, monkeypatch):
    verb(["up", "--at-login"], launchd)
    monkeypatch.setattr(mac, "holder", lambda _: 4242)
    monkeypatch.setattr(mac.service, "down", lambda *_: 0)
    assert verb(["down", "--at-login"], launchd) == 0
    assert not keep.plist().exists() and not launchd.loaded and not launchd.acted()


@pytest.mark.parametrize("purge", [[], ["--purge", "--confirm", "hostbox"]])
def test_uninstall_removes_the_login_item(launchd, purge):
    verb(["up", "--at-login"], launchd)
    assert verb(["host", "uninstall", *purge], launchd) == 0
    assert not keep.plist().exists() and not launchd.loaded


@pytest.mark.parametrize(("log", "disk", "holding", "lsof", "acted"), [
    ("The virtual machine is no longer live.", "disk", "41062\n", "", [STOP, START]),
    ("", "disk", "", "lsof -t disk failed: ", [STOP, START]),
    ("", "diffdisk", "", "lsof -t diffdisk failed: ", [STOP, START]),
    ("", "disk", "41062\n", "", []),
    ("", "diffdisk", "41062\n", "", []),
    ("", "disk", "", "lsof: [Errno 2] No such file or directory: 'lsof'", []),
    ("", "other", "", "lsof -t disk failed: ", []),
])  # fmt: skip
def test_a_vm_lima_says_runs_is_restarted_once_only_when_its_process_died(
    launchd, tmp_path, capsys, log, disk, holding, lsof, acted
):
    (tmp_path / ".lima/hostbox").mkdir(parents=True)
    (tmp_path / ".lima/hostbox/ha.stderr.log").write_text(log)
    (tmp_path / ".lima/hostbox" / disk).touch()
    launchd.holding, launchd.lsof = holding, lsof
    assert verb(["up"], launchd, healthy=False) == 0
    assert launchd.acted() == acted
    assert ("stopping, starting it" in capsys.readouterr().err) == bool(acted)


def test_the_keeper_starts_a_stopped_vm_and_waits_for_a_developer_hostboxd(
    launchd, monkeypatch
):
    launchd.listed, held = RUNNING | {"status": "Stopped"}, []
    assert keep.tick(launchd, lambda: False, held.append).startswith("started")
    assert launchd.acted() == [START] and held == [True]
    monkeypatch.setattr(keep, "holder", lambda _: 4242)
    assert "developer hostboxd" in keep.tick(launchd, lambda: False, held.append)
    assert launchd.acted() == [START] and held == [True, False]


def test_status_on_a_mac_says_whether_the_login_item_runs_and_the_mac_may_sleep(
    launchd, monkeypatch, capsys
):
    monkeypatch.setattr(mac.subprocess, "run", lambda *_, **__: Namespace(returncode=0))
    show = partial(mac.inside(("host", "status"), None, look=launchd), None,
                   build().parse_args(["host", "status"]))  # fmt: skip
    assert show() == 0 and "hostbox up --at-login" in capsys.readouterr().out
    verb(["up", "--at-login"], launchd) or capsys.readouterr()
    assert show() == 0 and "sudo pmset -a disablesleep 1" in capsys.readouterr().out


def test_up_points_an_installed_login_item_at_this_client(launchd, monkeypatch):
    python = keep.sys.executable
    monkeypatch.setattr(keep.sys, "executable", "/gone/0.1.1/venv/bin/python")
    verb(["up", "--at-login"], launchd)
    monkeypatch.setattr(keep.sys, "executable", python)
    assert verb(["up"], launchd) == 0 and launchd.loaded
    assert plistlib.loads(keep.plist().read_bytes())["ProgramArguments"][0] == python
    assert launchd.calls.count(("launchctl", "bootout", keep.JOB)) == 1


@pytest.mark.parametrize("item", [True, False])
def test_the_installer_refreshes_a_login_item_or_names_the_one_that_keeps_it_up(
    hostbox, tmp_path, monkeypatch, capsys, item
):
    monkeypatch.setenv("HOME", str(tmp_path))
    installer, python = Launchd(tmp_path, hostbox), sys.executable
    if item:
        monkeypatch.setattr(sys, "executable", "/gone/0.1.1/venv/bin/python")
        keep.add(installer)
        keep.load(installer)
        monkeypatch.setattr(sys, "executable", python)
    assert installer.install() == 0 and installer.loaded == item
    *_, then, last = capsys.readouterr().out.splitlines()
    if item:
        args = plistlib.loads(keep.plist().read_bytes())["ProgramArguments"]
        assert last == mac.THEN and args[0] == python
    else:
        assert (then, last) == (mac.THEN, mac.AT_LOGIN) and not keep.plist().exists()
        assert "hostbox up --at-login" in last


def test_status_shows_the_keepers_last_line_with_its_time(launchd, capsys):
    verb(["up", "--at-login"], launchd)
    assert "hostbox.log" not in keep.report(launchd)
    keep.note("the virtual machine runs")
    with keep.log().open("a") as log:
        log.write("Sat Nov 15 03:12:00 2026 started the virtual machine\n")
    said = keep.report(launchd)
    assert said.endswith("Sat Nov 15 03:12:00 2026 started the virtual machine")
    verb(["down"], launchd)
    assert "03:12" not in keep.report(launchd)


STOPPED = "the virtual machine hostbox is stopped: hostbox up starts it"


def lima_home(home, address):
    (home / ".hostbox/hosts").mkdir(parents=True)
    (home / ".hostbox/hosts/local.toml").write_text(
        f'address = "{address}"\ntoken = "hba_x"\ninstall_id = "i"\nlima = "hostbox"\n'
    )
    return {"PATH": os.environ["PATH"], "HOME": str(home)}


def test_a_stopped_vm_is_named_at_once_to_the_cli_and_to_an_agent(tmp_path):
    env = lima_home(tmp_path, CLOSED)
    said = unsleeping(env, "ls")
    assert said.returncode == 1 and STOPPED in said.stderr, said.stderr
    agent = Agent(env)
    try:
        refusal = agent.refusal("list_machines")
    finally:
        agent.close()
    assert refusal["code"] == "host_unavailable" and STOPPED in refusal["message"]
    assert refusal["next"].startswith("Stop, and tell the person")


def hang_up(listener):
    with suppress(OSError):
        while True:
            listener.accept()[0].close()


def test_a_vm_that_accepts_and_says_nothing_gets_the_retries_then_the_hint(tmp_path):
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        Thread(target=hang_up, args=(listener,), daemon=True).start()
        env = lima_home(tmp_path, f"http://127.0.0.1:{port}")
        said = subprocess.run([sys.executable, "-m", "hostbox", "ls"], env=env,
                              capture_output=True, text=True, timeout=60)  # fmt: skip
    assert said.returncode == 75 and "hostbox up starts it" in said.stderr
    assert STOPPED not in said.stderr


ELSEWHERE = [{"HOSTBOX_URL": "http://loopback:8817"},
             {"HOSTBOX_URL": "http://localhost:8817/other"},
             {"HOSTBOX_URL": "http://127.0.0.1:8931"}, {"HOSTBOX_URL": "https://a.example"},
             {"HOSTBOX_HOST": "devbox"}]  # fmt: skip
VERBS = [["down"], ["down", "--at-login"], ["up"], ["up", "--at-login"], ["doctor"],
         ["host", "status"], ["host", "uninstall"],
         ["host", "uninstall", "--purge", "--confirm", "hostbox"]]  # fmt: skip


@pytest.mark.parametrize("env", ELSEWHERE)
@pytest.mark.parametrize("argv", VERBS)
def test_no_verb_acts_on_the_vm_while_the_environment_names_another_host(
    launchd, monkeypatch, capsys, env, argv
):
    ran = []
    monkeypatch.setattr(mac.subprocess, "run", lambda *x, **_: ran.append(x))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    if argv[-1] in ("doctor", "status"):
        shown = mac.inside(tuple(argv), None, look=launchd)
        code = shown(None, build().parse_args(argv))
    else:
        code = verb(argv, launchd)
    said = capsys.readouterr().err
    assert code != 0 and launchd.calls == [] == ran and not keep.plist().exists()
    ((name, value),) = env.items()
    assert f"{name} is " in said and "virtual machine hostbox, at http" in said
    if value in ("http://127.0.0.1:8931", "devbox"):
        assert value in said
    else:
        assert value not in said
    assert "nothing is changed" in said and f"unset {name}" in said


def test_an_install_over_the_vm_is_refused_the_same_way(launchd, monkeypatch, capsys):
    monkeypatch.setenv("HOSTBOX_URL", "http://127.0.0.1:8931")
    assert launchd.install() == 1 and launchd.calls == []
    assert "HOSTBOX_URL is http://127.0.0.1:8931" in capsys.readouterr().err


@pytest.mark.parametrize("env", [
    {"HOSTBOX_URL": "http://127.0.0.1:8817"}, {"HOSTBOX_URL": "http://localhost:8817/"},
    {"HOSTBOX_HOST": "local", "HOSTBOX_URL": "https://a.example"},
])  # fmt: skip
def test_down_stops_the_vm_the_environment_names(launchd, monkeypatch, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert verb(["down"], launchd) == 0 and OFF in launchd.calls


def test_down_of_the_hostboxd_the_url_names_leaves_the_vm_and_its_login_item(
    launchd, monkeypatch
):
    verb(["up", "--at-login"], launchd)
    monkeypatch.setenv("HOSTBOX_URL", "http://127.0.0.1:8931")
    (mac.dirs().run / "hostboxd.url").write_text("http://127.0.0.1:8931")
    monkeypatch.setattr(mac, "holder", lambda _: 4242)
    monkeypatch.setattr(mac.service, "down", lambda *_: 0)
    assert verb(["down", "--at-login"], launchd) == 0
    assert keep.plist().exists() and launchd.loaded and OFF not in launchd.calls


@pytest.mark.parametrize("deaf", [True, False])
def test_down_says_when_the_vm_did_not_shut_down_cleanly(
    launchd, monkeypatch, capsys, deaf
):
    clock = iter(range(0, 9999, 7))
    monkeypatch.setattr(vm, "monotonic", lambda: next(clock))
    monkeypatch.setattr(vm.shut_down, "__defaults__", ("hostbox", lambda _: None))
    answer = launchd.__class__.__call__

    def stuck(self, argv, heard=None):
        if tuple(argv) == OFF:
            self.calls.append(OFF)
            if deaf:
                raise Failed("limactl shell failed: connection reset")
            return ""
        return answer(self, argv)

    monkeypatch.setattr(Launchd, "__call__", stuck)
    assert verb(["down"], launchd) == 0
    assert launchd.calls.index(OFF) < launchd.calls.index(STOP)
    said = capsys.readouterr().err
    assert "did not shut down cleanly" in said and "serialv.log" in said
    assert ("connection reset" if deaf else "120 seconds later") in said


@pytest.mark.parametrize("status", ["Running", "Stopped"])
def test_up_says_when_the_vm_started_and_never_finished_booting(
    launchd, monkeypatch, capsys, status
):
    launchd.listed, answer = RUNNING | {"status": "Stopped"}, Launchd.__call__

    def hung(self, argv, heard=None):
        if tuple(argv) == START:
            self.listed = RUNNING | {"status": status}
            raise Failed("limactl start timed out after 300 seconds")
        return answer(self, argv)

    monkeypatch.setattr(Launchd, "__call__", hung)
    assert verb(["up"], launchd) == 1
    said = capsys.readouterr().err
    assert "timed out after 300 seconds" in said
    booting = "never finished booting" in said and "serialv.log" in said
    assert booting == (status == "Running")


@pytest.mark.parametrize("reachable", [True, False])
def test_up_tells_a_vm_that_never_booted_from_a_hostboxd_that_is_silent(
    launchd, monkeypatch, capsys, reachable
):
    answer = Launchd.__call__

    def lost(self, argv, heard=None):
        if tuple(argv) == (*SHELL, "true") and not reachable:
            raise Failed("limactl shell failed: connection reset")
        return answer(self, argv)

    def silent():
        raise Failed("hostboxd did not answer")

    monkeypatch.setattr(Launchd, "__call__", lost)
    argv = build().parse_args(["up"])
    assert mac.up(None, argv, run=launchd, ready=silent, healthy=lambda: False) == 1
    said = capsys.readouterr().err
    assert ("never finished booting" in said) != reachable


@pytest.mark.parametrize(("name", "address", "recorded", "allowed"), [
    ("other", "https://remote.example", True, False),
    ("other", "http://127.0.0.1:8999", True, False),
    ("other", "http://127.0.0.1:8931", False, False),
    ("other", "http://127.0.0.1:8931", True, True),
    ("local", None, True, False),
    ("missing", None, True, False),
])  # fmt: skip
def test_locked_daemon_requires_matching_selection(
    launchd, monkeypatch, tmp_path, name, address, recorded, allowed
):
    from unittest.mock import Mock

    home = tmp_path / ".hostbox"
    if address:
        (home / "hosts/other.toml").write_text(
            f'address = "{address}"\ntoken = "fixture"\nscope = "host"\n'
        )
        (home / "hosts/.default").write_text("local\n")
    if recorded:
        (home / "hostboxd.url").write_text("http://127.0.0.1:8931")
    monkeypatch.setenv("HOSTBOX_HOST", name)
    monkeypatch.delenv("HOSTBOX_URL", raising=False)
    monkeypatch.setattr(mac, "holder", lambda _: 42)
    down = Mock(return_value=0)
    monkeypatch.setattr(mac.service, "down", down)
    assert verb(["down", "--at-login"], launchd) == (0 if allowed else 2)
    assert down.call_count == int(allowed) and not launchd.calls


@pytest.mark.parametrize("held", [None, 42])
def test_down_does_not_echo_private_addresses(launchd, monkeypatch, capsys, held):
    from unittest.mock import Mock

    monkeypatch.setenv("HOSTBOX_URL", "https://user:secret@private.example/path")
    monkeypatch.setattr(mac, "holder", lambda _: held)
    down = Mock()
    monkeypatch.setattr(mac.service, "down", down)
    assert verb(["down"], launchd) == 2
    down.assert_not_called()
    assert not launchd.calls
    said = capsys.readouterr().err
    assert "secret" not in said and "private.example" not in said


def test_locked_daemon_refuses_disagreeing_selectors(launchd, monkeypatch, tmp_path):
    from unittest.mock import Mock

    home = tmp_path / ".hostbox"
    (home / "hostboxd.url").write_text("http://127.0.0.1:8931")
    (home / "hosts/dev.toml").write_text(
        'address = "http://127.0.0.1:8931"\ntoken = "fixture"\nscope = "host"\n'
    )
    monkeypatch.setenv("HOSTBOX_HOST", "dev")
    monkeypatch.setenv("HOSTBOX_URL", "http://127.0.0.1:8999")
    monkeypatch.setattr(mac, "holder", lambda _: 42)
    down = Mock()
    monkeypatch.setattr(mac.service, "down", down)
    assert verb(["down"], launchd) == 2
    down.assert_not_called()
    assert not launchd.calls
