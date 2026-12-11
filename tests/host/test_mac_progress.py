import hashlib
import json
import os
import sys
import threading
import time
from argparse import Namespace
from itertools import pairwise

from hostbox.cli import mac as cli
from hostbox.host import mac
from hostbox.host.box import strict
from hostbox.host.mac import GIB, Vm, template
from hostbox.host.signed import kept
from hostbox.host.steps import Steps

BOUND, SILENT, TICK, GIVE_UP = 0.15, 0.8, 0.02, 20
DIGEST = hashlib.sha256(b"release").hexdigest()
LISTED = ("message", "mounts", "portForwards", "ssh")
KEY = hashlib.sha256(mac.IMAGE["location"].encode()).hexdigest()
STAND_IN = """
import os, pathlib, sys, time
argv, home = sys.argv[1:], pathlib.Path(os.environ["HOME"])
made, silent, err = home / "made", float(os.environ["SILENT"]), sys.stderr
def quiet(grow=None):
    now = lambda: float((home / "clock").read_text())
    deadline, give_up = now() + silent, time.monotonic() + float(os.environ["GIVE_UP"])
    while now() < deadline:
        if grow:
            with grow.open("ab") as file:
                file.write(bytes(2**20))
        if time.monotonic() > give_up:
            sys.exit("no step watched this wait")
        time.sleep(0.05)
if argv == ["--version"]:
    print("limactl version 2.2.1")
elif argv[:1] == ["list"]:
    made.exists() and print(made.read_text())
elif argv[:1] == ["create"]:
    made.write_text(os.environ["LISTED"])
elif argv[:1] == ["start"]:
    print("Downloading the image (ubuntu-24.04-server-cloudimg-arm64.img)", file=err)
    cache = home / "Library/Caches/lima/download/by-url-sha256" / os.environ["KEY"]
    cache.mkdir(parents=True)
    quiet(cache / "data.tmp.7.1")
    (cache / "data.tmp.7.1").rename(cache / "data")
    print('time="x" level=info msg="READY."', file=err)
elif argv[:1] == ["copy"] or "rm" in argv:
    quiet()
elif "mktemp" in argv:
    print("/tmp/hostbox.abcdefgh")
elif "sha256sum" in argv:
    print(os.environ["DIGEST"], argv[-1])
elif "--sha256" in argv:
    print("hostbox: loading the base image ...", file=err, flush=True)
    quiet()
    print("hostbox: loading the base image took 1 s", file=err)
    print("Self-test passed: a new machine ran uname -a, and is deleted.")
elif argv[-1:] == ["--json"]:
    print('{"installId": "i-1", "runtime": "docker", "isolation": "Isolation: x."}')
elif argv[-2:] == ["host", "status"]:
    print("Pool: 1 machines at once.")
"""


class Lockstep:
    """The install's clock, which moves a tick each time a step's watch looks at
    it and at no other time, so a stretch is long by what the install waits on
    and not by how the host schedules it. A wait no step watches never ends."""

    def __init__(self, path):
        self.now, self.path = 0.0, path
        self.moved(0.0)

    def moved(self, by):
        self.now += by
        (new := self.path.with_suffix(".new")).write_text(repr(self.now))
        new.replace(self.path)

    def __call__(self):
        if threading.current_thread() is not threading.main_thread():
            self.moved(TICK)
        return self.now

    def wait(self, seconds):
        until, give_up = self.now + seconds, time.monotonic() + GIVE_UP
        while self.now < until:
            assert time.monotonic() < give_up, "no step watched this wait"
            time.sleep(0.005)


class Stamped:
    """stderr, each line with the moment on the install's clock it was written."""

    def __init__(self, clock):
        self.lines, self.partial, self.clock = [], "", clock

    def write(self, text):
        self.partial += text
        *done, self.partial = self.partial.split("\n")
        self.lines += [(self.clock.now, line) for line in done]
        return len(text)

    def flush(self):
        pass


def test_no_stretch_of_a_mac_install_is_silent_for_long(tmp_path, monkeypatch):
    bin = tmp_path / "bin"
    bin.mkdir()
    (limactl := bin / "limactl").write_text(f"#!{sys.executable}\n{STAND_IN}")
    limactl.chmod(0o755)
    listed = json.loads(template(Vm(4, 4), True))
    config = {key: listed[key] for key in LISTED}
    vm = {"name": "hostbox", "status": "Stopped", "config": config}
    for name, value in (
        ("PATH", f"{bin}{os.pathsep}{os.environ['PATH']}"), ("HOME", str(tmp_path)),
        ("SILENT", str(SILENT)), ("KEY", KEY), ("DIGEST", DIGEST),
        ("LISTED", json.dumps(vm)), ("GIVE_UP", str(GIVE_UP)),
    ):  # fmt: skip
        monkeypatch.setenv(name, value)
    clock = Lockstep(tmp_path / "clock")
    monkeypatch.setattr(mac, "STEPS", Steps(clock, tick=TICK, still=BOUND))
    monkeypatch.setattr(cli, "kept", lambda *a: clock.wait(SILENT) or kept(*a))
    monkeypatch.setattr(sys, "stderr", err := Stamped(clock))
    tarball = tmp_path / "hostbox-0.1.0-linux-arm64.tar.gz"
    tarball.write_bytes(b"release")
    flags = dict(force=False, adopt=False, resize=False, expose=False, yes=False,
                 require_vm=False, runtime=None, pool_gib=None, dirty_limits=None,
                 pool_mem_mib=None, source=tarball, sha256=DIGEST,
                 measure_dirty_limits=False)  # fmt: skip
    assert cli.install(
        None, Namespace(**flags), facts=lambda: cli.Facts(8, 16 * GIB, "arm64", "15.1",
        False), run=strict, taken=lambda: None, ready=lambda: clock.wait(SILENT),
        save=lambda *_: None,
    ) == 0, err.lines  # fmt: skip
    times = [0.0, *(at for at, _ in err.lines), clock.now]
    gaps = [later - sooner for sooner, later in pairwise(times)]
    said = [line for _, line in err.lines]
    assert clock.now > 6 * SILENT, said
    assert max(gaps) < BOUND + 2 * TICK, said
    assert any(" MiB of 591 MiB fetched" in line for line in said), said
    inside = "hostbox: still loading the base image, "
    assert any(line.startswith(inside) for line in said), said
    for step in ("copying and checking the release on this Mac",
                 "removing the copies of the release", "waiting for hostboxd"):
        assert f"hostbox: still {step}, 0 s so far" in said, said  # fmt: skip


def test_a_mac_install_says_something_at_least_every_10_seconds():
    assert mac.STEPS.still == 10
    assert Steps().still == 30


def test_a_fetch_says_how_much_of_its_file_is_written(tmp_path):
    lima = mac.fetched(tmp_path, ".lima.*/lima.tar.gz")
    assert lima() == ""
    (tmp_path / ".lima.x1").mkdir()
    (tmp_path / ".lima.x1/lima.tar.gz").write_bytes(bytes(3 * 2**20 + 5))
    assert lima() == "3 MiB fetched"
    assert mac.fetched(tmp_path, ".lima.*/*", 40)() == "3 MiB of 40 MiB fetched"


def test_a_fetch_reads_the_file_written_last_and_no_count_when_two_were(tmp_path):
    image = mac.fetched(tmp_path, "data.tmp.*", 591)
    (stale := tmp_path / "data.tmp.3.1").write_bytes(bytes(500 * 2**20))
    (live := tmp_path / "data.tmp.9.1").write_bytes(bytes(2**20))
    os.utime(stale, ns=(10**18, 10**18))
    os.utime(live, ns=(2 * 10**18, 2 * 10**18))
    assert image() == "1 MiB of 591 MiB fetched"
    live.write_bytes(b"")
    os.utime(live, ns=(3 * 10**18, 3 * 10**18))
    assert image() == "0 MiB of 591 MiB fetched"
    os.utime(stale, ns=(3 * 10**18, 3 * 10**18))
    assert image() == ""
