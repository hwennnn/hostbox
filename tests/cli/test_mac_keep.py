import os
import plistlib
import socket
import subprocess
import sys
from argparse import Namespace
from contextlib import suppress
from functools import partial
from threading import Thread
from time import monotonic

import pytest
from cli_rig import CLOSED
from mcp_agent import Agent
from test_mac_install import RUNNING, Lima, saved_in_lima

from hostbox.cli import keep, mac
from hostbox.cli.parser import build
from hostbox.host.box import Failed

STOP = ("limactl", "stop", "hostbox")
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
    assert launchd.calls[-2:] == [("launchctl", "bootout", keep.JOB), STOP]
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
    started = monotonic()
    said = subprocess.run([sys.executable, "-m", "hostbox", "ls"], env=env,
                          capture_output=True, text=True, timeout=60)  # fmt: skip
    assert said.returncode == 1 and STOPPED in said.stderr
    assert monotonic() - started < 3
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
