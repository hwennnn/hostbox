import asyncio
import signal
import subprocess
import sys
from time import monotonic, sleep

from cli_rig import Rig

from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

HOLD = """
import asyncio
from pathlib import Path
import hostbox.daemon as daemon
from hostbox.cli.main import main
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.fake import FakeRuntime

armed, reached = Path({armed!r}), Path({reached!r})
runtime = {{"docker": DockerRuntime, "fake": FakeRuntime}}[{kind!r}]
real = getattr(runtime, {step!r})

async def held(self, *args, **kwargs):
    if not armed.exists():
        return await real(self, *args, **kwargs)
    if {when!r} == "after":
        await real(self, *args, **kwargs)
    reached.touch()
    await asyncio.sleep(3600)

setattr(runtime, {step!r}, held)
daemon.PORT = 0
raise SystemExit(main({argv!r}))
"""


class KillRig(Rig):
    """A real hostboxd that a test can freeze at one runtime call and kill."""

    def __init__(self, home, kind, **given):
        super().__init__(home, **given)
        self.kind, self.hold = kind, None
        self.armed, self.reached = home / "armed", home / "reached"
        self.hostbox = home / ".hostbox"

    def launch(self, *argv):
        if self.hold is None:
            return super().launch(*argv)
        step, when = self.hold
        code = HOLD.format(
            armed=str(self.armed), reached=str(self.reached), kind=self.kind,
            step=step, when=when, argv=list(argv),
        )  # fmt: skip
        return [sys.executable, "-c", code]

    def start(self, hold=None):
        self.hold = hold
        self.up("--runtime", self.kind)
        self.client = Client(self.url, (self.hostbox / "token").read_text())
        return self

    def kill(self):
        self.process.send_signal(signal.SIGKILL)
        self.process.wait(10)

    def await_reached(self):
        deadline = monotonic() + 60
        while not self.reached.exists():
            assert monotonic() < deadline, "hostboxd never reached the held step"
            sleep(0.02)

    def exec_in_the_background(self, machine, line):
        argv = [sys.executable, "-m", "hostbox", "exec", machine, line]
        quiet = subprocess.DEVNULL
        return subprocess.Popen(argv, env=self.env(), stdout=quiet, stderr=quiet)

    @property
    def store(self):
        return Store(self.hostbox / "hostbox.sqlite3")

    @property
    def install_id(self):
        return self.store.meta.install_id

    def execs(self, machine_id):
        with self.store.transaction() as tx:
            return tx.execs(machine_id)

    def runtime(self):
        if self.kind == "docker":
            return DockerRuntime(self.install_id)
        caps = Capabilities(True, False, False, False, 0)
        return FakeRuntime(caps, self.install_id, state_dir=self.hostbox / "fake")

    def disks(self):
        return {d.machine_id for d in asyncio.run(self.runtime().list_disks())}

    def instances(self):
        found = asyncio.run(self.runtime().list_instances())
        return sorted(i.machine_id for i in found)
