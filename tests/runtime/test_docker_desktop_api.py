"""The desktop through a real hostboxd on Docker: the CLI starts it, and the wall
from tests/runtime/test_docker_desktop.py holds after that start."""

import fcntl
import json
import struct
import tempfile
import zlib
from pathlib import Path
from time import monotonic

import pytest
from cli_rig import Rig
from test_docker_desktop import WALL
from test_up_docker import docker, left

from hostbox.cli.template import build
from hostbox.client.client import Client, HostboxError
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.store.store import Store

pytestmark = pytest.mark.docker
# A user's hostboxd cannot claim uids in a root-owned /run/hostbox.
CLAIMED = "import hostbox.runtime.uid_claims as c, pathlib; c.CLAIMS = pathlib.Path(%r)"


class Claiming(Rig):
    def launch(self, *argv):
        python, flag, code = super().launch(*argv)
        return [python, flag, CLAIMED % str(self.home / "uids") + code]


@pytest.fixture
def rig(tmp_path):
    lock = Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        build("base")
        build("desktop")
        rig = Claiming(tmp_path, DOCKER_SOCKET=find_docker_socket())
        rig.up("--runtime", "docker")
        rig.install_id = Store(tmp_path / ".hostbox/hostbox.sqlite3").meta.install_id
        rig.client = Client(rig.url, (tmp_path / ".hostbox/token").read_text())
        yield rig
        rig.stop()
        containers, volumes = left(rig.install_id)
        if containers:
            docker("rm", "-f", *containers)
        if volumes:
            docker("volume", "rm", *volumes)


def drawn(rig, path: Path) -> tuple[int, int] | None:
    """The size of a screenshot with more than a flat colour on it, or None."""
    if rig("desktop", "screenshot", "d", "-o", str(path)).returncode:
        return None
    png = path.read_bytes()
    idat, at = b"", 8
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at : at + 8])
        idat += png[at + 8 : at + 8 + size] if kind == b"IDAT" else b""
        at += size + 12
    shades = len(set(zlib.decompress(idat)))
    return struct.unpack(">II", png[16:24]) if shades > 32 else None


def first_drawn(rig, path: Path, began: float) -> tuple[int, int]:
    while monotonic() - began < 60:
        if size := drawn(rig, path):
            print(f"start to a drawn screenshot: {monotonic() - began:.1f}s")
            return size
    raise AssertionError("no drawn screenshot in 60 seconds")


def test_a_desktop_started_through_the_api_is_drawn_and_walled(rig):
    key, value = "DESKTOP_ENV_PROBE", "machine-env-must-stay-with-agent"
    made = rig("create", "--name", "d", "--template", "desktop", "--json",
               "--env", f"{key}={value}")
    assert made.returncode == 0, made.stderr
    began = monotonic()
    on = json.loads(rig("desktop", "start", "d", "--json").stdout)
    print(f"desktop start answered in {monotonic() - began:.1f}s")
    assert (on["running"], on["width"], on["height"]) == (True, 1280, 800)
    assert first_drawn(rig, rig.home / "one.png", began) == (1280, 800)
    assert rig.client.exec("d", {"cmd": f"printenv {key}"})["stdout"] == value + "\n"
    # The machine's own container: the install's egress proxy carries no machine label.
    ours = f"label=hostbox.install={rig.install_id}"
    container, = docker("ps", "-q", "-f", ours, "-f", "label=hostbox.machine")
    checked = docker("exec", "--privileged", "-u", "0", container, "python3", "-c", """
import pathlib, subprocess, sys
pids = subprocess.check_output(['pgrep', '-u', 'desktop'], text=True).split()
assert pids
checked = 0
for pid in pids:
    try:
        env = pathlib.Path(f'/proc/{pid}/environ').read_bytes()
    except FileNotFoundError:
        continue
    assert all(probe.encode() not in env for probe in sys.argv[1:]), pid
    checked += 1
print(checked)
""", key, value)
    assert int(checked[0]) > 0
    assert rig.client.desktop("d", {"action": "start", "width": 800}) == on
    rig.stop()
    rig.up("--runtime", "docker")
    rig.client = Client(rig.url, (rig.home / ".hostbox/token").read_text())
    status = rig.client.desktop("d", {})
    assert (status["running"], status["width"], status["height"]) == (True, 1280, 800)
    assert rig.client.screenshot("d").startswith(b"\x89PNG\r\n\x1a\n")
    for act, line in WALL.items():
        theirs = rig.client.exec("d", {"cmd": line})
        print(act, theirs["exitCode"], theirs["stdout"][:80], theirs["stderr"][:80])
        assert theirs["exitCode"] != 0 or theirs["stdout"].strip() in ("", "0"), act
    assert rig.client.exec("d", {"cmd": "id -un"})["stdout"] == "agent\n"
    try:
        rig.client.exec("d", {"cmd": "id -un", "user": "desktop"})
    except HostboxError as error:
        assert error.error["code"] == "unknown_field"
    else:
        raise AssertionError("exec took a user")
    assert json.loads(rig("desktop", "stop", "d", "--json").stdout)["running"] is False
    assert rig.client.exec("d", {"cmd": "pgrep -u desktop"})["stdout"] == ""
    began = monotonic()
    again = rig.client.desktop("d", {"action": "start", "width": 1024, "height": 768})
    assert again["running"] is True
    assert first_drawn(rig, rig.home / "two.png", began) == (1024, 768)
    rig.client.settle(rig.client.act("d", "stop"))
    rig.client.settle(rig.client.act("d", "start"))
    assert rig.client.desktop("d", {})["running"] is False
