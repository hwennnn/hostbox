import os
import pty
import re
import select
import subprocess
import sys
import termios
from time import monotonic

LAUNCH = """
import hostbox.daemon as daemon
from hostbox.cli.main import main
daemon.PORT = 0
raise SystemExit(main({argv!r}))
"""
LATE_LAUNCH = """
from datetime import UTC, datetime, timedelta
from functools import partial
import hostbox.daemon as daemon
import hostbox.engine.reaper as reaper
from hostbox.cli.main import main
daemon.PORT = 0
reaper.TICK_SECONDS = 3600
ahead = lambda: datetime.now(UTC) + timedelta(minutes=2)
daemon.create_app = partial(daemon.create_app, now=ahead)
raise SystemExit(main({argv!r}))
"""
UNSLEEPING = """
import sys, time
def slept(seconds):
    raise SystemExit(f"hostbox slept {seconds} s, as a retry does")
time.sleep = slept
from hostbox.cli.main import main
raise SystemExit(main(sys.argv[1:]))
"""
CLOSED = "http://127.0.0.1:9"
FIRST_RUN = (
    ("ls",), ("token", "create", "laptop"), ("token", "ls"),
    ("token", "revoke", "laptop"),
)  # fmt: skip
TTY_SECONDS = 60


class Rig:
    def __init__(self, home, **given):
        self.home, self.url, self.process, self.given = home, CLOSED, None, given

    def env(self, **extra):
        base = {"PATH": os.environ["PATH"], "HOME": str(self.home)}
        given = {name: value for name, value in self.given.items() if value is not None}
        return base | given | {"HOSTBOX_URL": self.url} | extra

    def launch(self, *argv):
        code = LAUNCH.format(argv=list(argv))
        return [sys.executable, "-c", code]

    def up(self, *flags):
        self.process = subprocess.Popen(
            self.launch("up", *(flags or ("--runtime", "fake"))), env=self.env(),
            stderr=subprocess.PIPE, text=True,
        )  # fmt: skip
        for line in self.process.stderr:
            if found := re.search(r"running on (http://127\.0\.0\.1:\d+)", line):
                self.url = found.group(1)
                return self
        raise AssertionError("hostboxd exited before it listened")

    def stop(self):
        if self.process and self.process.poll() is None:
            self.process.terminate()
            self.process.wait(10)

    def __call__(self, *argv, **extra):
        return subprocess.run(
            [sys.executable, "-m", "hostbox", *argv], env=self.env(**extra),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )  # fmt: skip

    def piped(self, *argv, **extra):
        return subprocess.run(
            [sys.executable, "-m", "hostbox", *argv], env=self.env(**extra),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=60,
        ).stdout  # fmt: skip

    def on_tty(self, *argv, **extra):
        """Stdout and stderr are a terminal that passes bytes on as they are."""
        screen, side = pty.openpty()
        modes = termios.tcgetattr(side)
        modes[1] &= ~termios.OPOST
        termios.tcsetattr(side, termios.TCSANOW, modes)
        process = subprocess.Popen(
            [sys.executable, "-m", "hostbox", *argv], env=self.env(**extra),
            stdin=subprocess.DEVNULL, stdout=side, stderr=side,
        )  # fmt: skip
        seen, deadline = b"", monotonic() + TTY_SECONDS
        while monotonic() < deadline:
            if select.select([screen], [], [], 0.05)[0]:
                seen += os.read(screen, 2**16)
            elif process.poll() is not None:
                break
        process.kill()
        process.wait()
        os.close(screen)
        os.close(side)
        return seen.decode()


def unsleeping(env, *argv):
    """A command that answers at once: any sleep, which a retry takes, ends it."""
    return subprocess.run(
        [sys.executable, "-c", UNSLEEPING, *argv], env=env, stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip


class LateReaper(Rig):
    """The reaper ticks only when asked, and sees a clock 2 minutes ahead."""

    def launch(self, *argv):
        return [sys.executable, "-c", LATE_LAUNCH.format(argv=list(argv))]
