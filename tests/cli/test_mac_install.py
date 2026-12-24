import hashlib
import json
import socket
import subprocess
import sys
import threading
import tomllib
from argparse import Namespace
from functools import partial
from time import monotonic

import pytest

from hostbox.cli import host, mac
from hostbox.cli.main import main
from hostbox.cli.parser import build
from hostbox.client.client import Client
from hostbox.host.mac import Vm, template

KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINEzHJXQwN9RnNgZVWw/lUjFv6ugA0lXEIiVteelTb1b"
LISTED = ("message", "mounts", "portForwards", "ssh")
RUNNING = {
    "name": "hostbox",
    "status": "Running",
    "config": {k: json.loads(template(Vm(4, 4), True))[k] for k in LISTED},
}
CLOSED = "http://127.0.0.1:9"  # fmt: skip
POOL = "Pool: 1 machine at once, 9 GiB for all disks and snapshots."


def here(machine="arm64", root=False):
    return lambda: mac.Facts(8, 16 * 2**30, machine, "15.1", root)


class Lima:
    def __init__(self, tmp_path, rig=None, runtime="docker"):
        self.calls, self.rig, self.runtime, self.listed = [], rig, runtime, RUNNING
        self.tarball = tmp_path / "hostbox-0.1.0-linux-arm64.tar.gz"
        self.tarball.write_bytes(b"release")
        self.digest = hashlib.sha256(b"release").hexdigest()
        (tmp_path / "SHA256SUMS").write_text(f"{self.digest}  {self.tarball.name}\n")

    def __call__(self, argv, heard=None):
        self.calls.append(argv := tuple(argv))
        if self.rig:
            owner = Client(self.rig.url, (self.rig.home / ".hostbox/token").read_text())
        match argv:
            case ("limactl", "--version"):
                return "limactl version 2.2.1\n"
            case ("limactl", "list", *_):
                return json.dumps(self.listed) + "\n"
            case (*_, "systemctl", "poweroff"):
                self.listed = self.listed | {"status": "Stopped"}
            case ("limactl", "start", *_):
                self.listed = self.listed | {"status": "Running"}
            case (*_, "host", "status", "--json"):
                said = {
                    "isolation": "Isolation: shared kernel.",
                    "runtime": self.runtime,
                }
                return json.dumps(said | {"installId": owner.host()["installId"]})
            case (*_, "host", "status"):
                return f"hostbox 0.1.0.\n{POOL}\nIsolation: shared kernel.\n"
            case (*_, "token", "create", "--host=.", "--json", "--owner", "--", name):
                made = owner.create_token({"name": name, "scope": "owner"})
                return json.dumps(made, indent=2)
            case (*_, "cat", "/etc/ssh/ssh_host_ed25519_key.pub"):
                return f"{KEY} root@lima\n"
            case (*_, "mktemp", "-d", _):
                return "/tmp/hostbox.AbC12345\n"
            case (*_, "sha256sum", path):
                return f"{self.digest}  {path}\n"
        return ""

    def install(self, facts=None, **given):
        flags = dict(force=False, adopt=False, resize=False, expose=False,
                     require_vm=False, runtime=None, pool_gib=None, dirty_limits=None,
                     pool_mem_mib=None, source=self.tarball, yes=False,
                     sha256=self.digest, measure_dirty_limits=False)  # fmt: skip
        return mac.install(
            None, Namespace(**flags | given), facts=facts or here(), run=self,
            taken=lambda: None, ready=lambda: None,
            save=mac.saver(self.rig.url if self.rig else CLOSED),
        )  # fmt: skip


@pytest.mark.parametrize(("platform", "run"), [("darwin", "mac.install"),
                                               ("linux", "host.install")])  # fmt: skip
def test_host_install_on_a_mac_is_the_mac_install(monkeypatch, platform, run):
    monkeypatch.setattr("hostbox.cli.parser.MAC", platform == "darwin")
    assert build().parse_args(["host", "install", "--from", "t"]).run.where == run


@pytest.mark.parametrize("runtime", ["docker", "firecracker"])
def test_a_mac_install_pairs_and_saves_the_host_local(
    hostbox, tmp_path, capsys, monkeypatch, runtime
):
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".lima/hostbox").mkdir(parents=True)
    (tmp_path / ".lima/hostbox/disk").write_bytes(b"\0" * 4096)
    lima = Lima(tmp_path, hostbox, runtime)
    assert lima.install() == 0
    saved = tomllib.loads((tmp_path / ".hostbox/hosts/local.toml").read_text())
    answer = Client(hostbox.url, saved["token"]).host()
    assert (saved["address"], answer["installId"]) == (hostbox.url, saved["install_id"])
    out = capsys.readouterr().out
    mac_line = f"{mac.MAC_LINE}\n" if runtime == "docker" else ""
    said = f"Isolation: shared kernel.\n{mac_line}{POOL}\nhostbox's virtual machine"
    assert out.startswith(said)
    assert "This Mac has" in out.split("\n")[3 if mac_line else 2]
    assert out.split("\n")[4 if mac_line else 3] == "Where the time went:"
    assert out.endswith(f"\nthen: hostbox token create laptop\n{mac.AT_LOGIN}\n")
    copy = next(call for call in lima.calls if call[1] == "copy")
    (copied,) = copy[2:-1]
    assert copied.endswith(f"/{lima.tarball.name}") and copied != str(lima.tarball)


def test_a_rerun_keeps_the_saved_token_so_its_machines_stay_in_view(
    hostbox, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    lima = Lima(tmp_path, hostbox)
    assert lima.install() == 0
    first = (path := tmp_path / ".hostbox/hosts/local.toml").read_text()
    assert lima.install() == 0
    assert path.read_text() == first
    owner = Client(hostbox.url, (hostbox.home / ".hostbox/token").read_text())
    owner.revoke_token(next(t["id"] for t in owner.tokens() if t["scope"] == "own"))
    assert lima.install() == 0
    assert tomllib.loads(path.read_text())["token"] != tomllib.loads(first)["token"]


def test_a_mac_install_from_sha256_needs_nothing_beside_the_tarball(
    hostbox, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    lima = Lima(tmp_path, hostbox)
    (tmp_path / "SHA256SUMS").unlink()
    assert lima.install() == 0
    install = next(call for call in lima.calls if "--sha256" in call)
    assert install[-5:] == ("--from", f"/tmp/hostbox.AbC12345/{lima.tarball.name}",
                            "--sha256", lima.digest, "--dedicated")  # fmt: skip


@pytest.mark.parametrize(
    ("facts", "given", "gone", "reason"),
    [
        (here(root=True), {}, None, "without sudo"),
        (here(machine="x86_64"), {}, None, "Intel"),
        (here(), {"expose": True}, None, "--expose"),
        (here(), {"sha256": "0" * 64}, None, "does not match"),
        (here(), {"sha256": None}, None, "no release key"),
        (here(), {"source": "hostbox-0.1.0-linux-amd64.tar.gz"}, None, "linux-arm64"),
    ],
)
def test_a_refused_mac_install_runs_no_limactl(
    tmp_path, capsys, facts, given, gone, reason
):
    lima = Lima(tmp_path)
    if gone:
        (tmp_path / gone).unlink()
    if "source" in given:
        given["source"] = lima.tarball.rename(tmp_path / given["source"])
    assert lima.install(facts, **given) == 1
    assert reason in capsys.readouterr().err
    assert lima.calls == []


def test_a_hostboxd_that_never_answers_says_where_to_look():
    with pytest.raises(host.Failed, match=r"journalctl.*ha\.stderr\.log"):
        host.wait_for_hostboxd(CLOSED, mac.LOOK, 0.3)


def test_a_hostboxd_that_accepts_and_never_answers_cannot_outlast_the_wait():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        held = []
        accept = threading.Thread(target=lambda: held.append(server.accept()))
        accept.start()
        started = monotonic()
        with pytest.raises(host.Failed, match="did not answer"):
            host.wait_for_hostboxd(f"http://127.0.0.1:{server.getsockname()[1]}",
                                   mac.LOOK, 0.5)  # fmt: skip
        assert monotonic() - started < 2
        accept.join()
        held[0][0].close()


def test_the_port_check_finds_a_listener_and_then_none():
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]
        assert mac.taken(port)
    assert mac.taken(port) is None


def saved_in_lima(home):
    (home / ".hostbox/hosts").mkdir(parents=True)
    (home / ".hostbox/hosts/local.toml").write_text(
        'address = "http://127.0.0.1:8817"\ntoken = "hba_x"\nlima = "hostbox"\n'
    )


@pytest.mark.parametrize("verb", ["up", "down"])
def test_up_and_down_on_a_mac_start_and_stop_its_virtual_machine(
    tmp_path, monkeypatch, capsys, verb
):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved_in_lima(tmp_path)
    lima = Lima(tmp_path)
    args = build().parse_args([verb])
    lima.listed = RUNNING | {"status": "Stopped" if verb == "up" else "Running"}
    given = {"ready": lambda: lima.calls.append(("ready",)), "healthy": lambda: False}
    given = given if verb == "up" else {}
    assert getattr(mac, verb)(None, args, run=lima, **given) == 0
    start = [("limactl", "start", "--tty=false", "hostbox"), ("ready",)]
    acted = [c for c in lima.calls if {"start", "stop", "ready"} & {*c[:2]}]
    assert acted == (start if verb == "up" else [])
    assert lima.listed["status"] == ("Running" if verb == "up" else "Stopped")
    assert "hostbox" in capsys.readouterr().out


@pytest.mark.parametrize(("argv", "held"), [(["up"], None), (["down"], None),
                                             (["up", "--runtime", "docker"], None),
                                             (["up"], 1), (["down"], 1)])  # fmt: skip
def test_up_and_down_on_a_mac_with_no_virtual_machine_are_the_developer_ones(
    tmp_path, monkeypatch, argv, held
):
    monkeypatch.setenv("HOME", str(tmp_path))
    if "--runtime" in argv or held:
        saved_in_lima(tmp_path)
    monkeypatch.setattr(mac, "holder", lambda _: held)
    monkeypatch.setattr(f"hostbox.cli.service.{argv[0]}", lambda *_: 7)
    assert getattr(mac, argv[0])(None, build().parse_args(argv), run=None) == 7


def test_uninstall_on_a_mac_keeps_the_vm_and_purge_deletes_it(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved_in_lima(tmp_path)
    lima = Lima(tmp_path)
    uninstall = partial(mac.uninstall, run=lima)
    assert uninstall(None, build().parse_args(["host", "uninstall"])) == 0
    assert lima.listed["status"] == "Stopped"
    assert "hostbox up starts it" in capsys.readouterr().out
    refused = build().parse_args(["host", "uninstall", "--purge", "--confirm", "x"])
    assert uninstall(None, refused) == 1
    assert "--confirm hostbox" in capsys.readouterr().err
    purge = ["host", "uninstall", "--purge", "--confirm", "hostbox"]
    assert uninstall(None, build().parse_args(purge)) == 0
    assert lima.calls[-1] == ("limactl", "delete", "--force", "hostbox")
    assert not (tmp_path / ".hostbox").exists()


@pytest.mark.parametrize("path", ["lima", "none"])
def test_purge_on_a_mac_with_no_vm_removes_the_client(
    tmp_path, monkeypatch, capsys, path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    if path == "none":
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
    (tmp_path / ".hostbox/opt/1.0.0/venv/bin").mkdir(parents=True)
    (tmp_path / ".local/bin").mkdir(parents=True)
    (tmp_path / ".local/bin/hostbox").symlink_to(tmp_path / ".hostbox/opt/1.0.0")
    uninstall = partial(mac.uninstall, run=lambda argv: "")
    assert uninstall(None, build().parse_args(["host", "uninstall"])) == 1
    assert "no virtual machine" in capsys.readouterr().err
    purge = ["host", "uninstall", "--purge", "--confirm", "hostbox"]
    assert uninstall(None, build().parse_args(purge)) == 0
    assert "removed: its client" in capsys.readouterr().out
    assert not (tmp_path / ".hostbox").exists() and not (tmp_path / ".local").exists()


def test_uninstall_on_a_mac_leaves_a_vm_hostbox_did_not_make(tmp_path, capsys):
    lima = Lima(tmp_path)
    lima.listed = {"name": "hostbox", "status": "Running", "config": {}}
    purge = ["host", "uninstall", "--purge", "--confirm", "hostbox"]
    assert mac.uninstall(None, build().parse_args(purge), run=lima) == 1
    assert "did not make" in capsys.readouterr().err
    assert [call[1] for call in lima.calls] == ["list"]


def test_doctor_and_host_status_on_a_mac_run_in_its_virtual_machine(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    ran = []
    done = Namespace(returncode=3)
    monkeypatch.setattr(mac.subprocess, "run", lambda x, **_: ran.append(x) or done)
    here = mac.inside(("doctor",), lambda *_: 1)
    assert here(None, build().parse_args(["doctor"])) == 1 and ran == []
    saved_in_lima(tmp_path)
    for argv in (["doctor", "--isolation"], ["host", "status", "--json"]):
        assert mac.inside(tuple(argv[:-1]), None)(None, build().parse_args(argv)) == 3
    shell = ["limactl", "shell", "--workdir", "/", "hostbox", "sudo", "hostbox"]
    assert ran == [[*shell, "doctor", "--isolation"],
                   [*shell, "host", "status", "--json"]]  # fmt: skip


def test_doctor_on_a_mac_adds_the_macs_own_disk_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved_in_lima(tmp_path)
    done = Namespace(returncode=0)
    monkeypatch.setattr(mac.subprocess, "run", lambda x, **_: done)
    monkeypatch.setattr(mac, "vm_disk_line", lambda: "the Mac's disk line")
    assert mac.inside(("doctor",), None)(None, build().parse_args(["doctor"])) == 0
    said = capsys.readouterr().out
    assert said.startswith("the Mac's disk line\nLogin item: ")
    assert "\n\nClients:\n" in said and "\ncursor: not installed\n" in said
    ran = []
    done = Namespace(returncode=1, stdout='{"ready": false}\n')
    monkeypatch.setattr(mac.subprocess, "run", lambda x, **kw: ran.append(kw) or done)
    asked = build().parse_args(["doctor", "--json"])
    assert mac.inside(("doctor",), None)(None, asked) == 1
    found = json.loads(capsys.readouterr().out)
    assert found["ready"] is False and ran[0]["stdout"] == mac.subprocess.PIPE
    assert {"client": "cursor", "said": "not installed"}.items() <= next(
        x for x in found["clients"] if x["client"] == "cursor").items()  # fmt: skip
    done.stdout = "hostbox: not JSON\n"
    assert mac.inside(("doctor",), None)(None, asked) == 1
    assert capsys.readouterr().out == "hostbox: not JSON\n"


VERBS = [["up"], ["down"], ["doctor"], ["host", "status"], ["host", "uninstall"]]


@pytest.mark.parametrize("argv", VERBS)
def test_a_mac_without_limactl_says_so_in_a_line(tmp_path, monkeypatch, capsys, argv):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr("hostbox.cli.parser.MAC", True)
    saved_in_lima(tmp_path)
    assert main(argv) == 1
    said = capsys.readouterr().err.splitlines()
    assert said[-1].startswith("hostbox: ") and "limactl" in said[-1]


def test_a_hostbox_the_suite_starts_finds_no_saved_host_and_no_real_limactl():
    argv = [sys.executable, "-m", "hostbox", "hosts", "ls"]
    listed = subprocess.run(argv, capture_output=True, text=True, check=True)
    assert listed.stdout.startswith("No hosts."), listed.stdout
    for tool in ("limactl", "launchctl", "caffeinate"):
        done = subprocess.run([tool, "list"], capture_output=True, text=True)
        assert done.returncode == 127 and "a fake of its own" in done.stderr


def test_a_mac_refusal_reaches_the_terminal_with_no_control_character(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("HOME", str(tmp_path))
    saved_in_lima(tmp_path)
    lima = Lima(tmp_path)

    def run(argv):
        if argv[:2] == ("limactl", "delete"):
            raise host.Failed("limactl failed: gone\x1b[2J\nhostbox is removed.")
        return lima(argv)

    purge = ["host", "uninstall", "--purge", "--confirm", "hostbox"]
    assert mac.uninstall(None, build().parse_args(purge), run=run) == 1
    said = capsys.readouterr().err
    last = "hostbox: limactl failed: gone\ufffd[2J\ufffdhostbox is removed.\n"
    assert said.endswith(last)
    assert "\x1b" not in said
