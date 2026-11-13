import hashlib
import json
import socket
import threading
import tomllib
from argparse import Namespace
from time import monotonic

import pytest

from hostbox.cli import host, mac
from hostbox.cli.parser import build
from hostbox.client.client import Client
from hostbox.host.mac import Vm, template

LISTED = ("message", "mounts", "portForwards", "ssh")
RUNNING = {
    "name": "hostbox",
    "status": "Running",
    "config": {k: json.loads(template(Vm(4, 4), True))[k] for k in LISTED},
}
CLOSED = "http://127.0.0.1:9"  # fmt: skip


def here(machine="arm64", root=False):
    return lambda: mac.Facts(8, 16 * 2**30, machine, "15.1", root)


class Lima:

    def __init__(self, tmp_path, rig=None, runtime="docker"):
        self.calls, self.rig, self.runtime = [], rig, runtime
        self.tarball = tmp_path / "hostbox-0.1.0-linux-arm64.tar.gz"
        self.tarball.write_bytes(b"release")
        self.digest = hashlib.sha256(b"release").hexdigest()
        (tmp_path / "SHA256SUMS").write_text(f"{self.digest}  {self.tarball.name}\n")

    def __call__(self, argv):
        self.calls.append(argv := tuple(argv))
        if self.rig:
            owner = Client(self.rig.url, (self.rig.home / ".hostbox/token").read_text())
        match argv:
            case ("limactl", "--version"):
                return "limactl version 2.2.1\n"
            case ("limactl", "list", *_):
                return json.dumps(RUNNING) + "\n"
            case (*_, "host", "status", "--json"):
                said = {
                    "isolation": "Isolation: shared kernel.",
                    "runtime": self.runtime,
                }
                return json.dumps(said | {"installId": owner.host()["installId"]})
            case (*_, "sudo", "hostbox", "pair"):
                return owner.make_pair_code()["code"]
            case (*_, "mktemp", "-d", _):
                return "/tmp/hostbox.AbC12345\n"
            case (*_, "sha256sum", path):
                return f"{self.digest}  {path}\n"
        return ""

    def install(self, facts=None, **given):
        flags = dict(force=False, adopt=False, resize=False, expose=False,
                     require_vm=False, runtime=None, source=self.tarball,
                     sha256=self.digest)  # fmt: skip
        return mac.install(
            None, Namespace(**flags | given), facts=facts or here(), run=self,
            taken=lambda: None, ready=lambda: None,
            save=mac.saver(self.rig.url if self.rig else CLOSED),
        )  # fmt: skip


@pytest.mark.parametrize(("platform", "run"), [("darwin", mac.install),
                                               ("linux", host.install)])  # fmt: skip
def test_host_install_on_a_mac_is_the_mac_install(monkeypatch, platform, run):
    monkeypatch.setattr("hostbox.cli.parser.MAC", platform == "darwin")
    assert build().parse_args(["host", "install", "--from", "t"]).run is run


@pytest.mark.parametrize("runtime", ["docker", "firecracker"])
def test_a_mac_install_pairs_and_saves_the_host_local(
    hostbox, tmp_path, capsys, monkeypatch, runtime
):
    monkeypatch.setenv("HOME", str(tmp_path))
    lima = Lima(tmp_path, hostbox, runtime)
    assert lima.install() == 0
    saved = tomllib.loads((tmp_path / ".hostbox/hosts/local.toml").read_text())
    answer = Client(hostbox.url, saved["token"]).host()
    assert (saved["address"], answer["installId"]) == (hostbox.url, saved["install_id"])
    out = capsys.readouterr().out
    mac_line = f"{mac.MAC_LINE}\n" if runtime == "docker" else ""
    assert out.startswith(f"Isolation: shared kernel.\n{mac_line}Saved this host as")
    assert out.endswith("\nthen: hostbox token create <name>\n")
    copy = next(call for call in lima.calls if call[1] == "copy")
    (copied,) = copy[2:-1]
    assert copied.endswith(f"/{lima.tarball.name}") and copied != str(lima.tarball)


def test_a_mac_install_from_sha256_needs_nothing_beside_the_tarball(
    hostbox, tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    lima = Lima(tmp_path, hostbox)
    (tmp_path / "SHA256SUMS").unlink()
    assert lima.install() == 0
    install = next(call for call in lima.calls if "--sha256" in call)
    assert install[-4:] == ("--from", f"/tmp/hostbox.AbC12345/{lima.tarball.name}",
                            "--sha256", lima.digest)  # fmt: skip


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
