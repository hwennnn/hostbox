"""The Mac's login item: it starts hostbox's virtual machine at login, starts it again
when it stops or dies, and holds off idle sleep while it runs."""

import os
import plistlib
import subprocess
import sys
import traceback
from contextlib import suppress
from pathlib import Path
from time import ctime, sleep

from hostbox.cli.host import URL
from hostbox.client.client import Client, HostboxError
from hostbox.dirs import dirs
from hostbox.host import mac
from hostbox.host.box import Failed
from hostbox.host.plan import Refused
from hostbox.lock import holder

LABEL, DOMAIN = "hostbox", f"gui/{os.getuid()}"
JOB = f"{DOMAIN}/{LABEL}"
STOP = ("limactl", "stop", mac.NAME)


def plist() -> Path:
    return Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"


def log() -> Path:
    return Path.home() / "Library/Logs/hostbox.log"


def bounded(argv) -> str:
    """strict, with a deadline, so a hung limactl cannot hold the keeper forever."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, check=True, timeout=300).stdout  # fmt: skip
    except subprocess.CalledProcessError as why:
        said = (why.stderr or why.stdout).strip()
        raise Failed(f"{' '.join(argv)} failed: {said}") from why
    except (subprocess.TimeoutExpired, OSError) as why:
        raise Failed(str(why)) from why


def healthy() -> bool:
    try:
        Client(URL, None).request("GET", "/healthz", budget=0, timeout=3)
        return True
    except HostboxError:
        return False


def dead(run) -> bool:
    """macOS ended the virtual machine's process and Lima still says Running: its
    log says the machine is no longer live, or no process holds its disk. A disk
    that is not found, or an lsof that could not say, is not a death."""
    folder = Path.home() / ".lima" / mac.NAME
    with suppress(OSError), (folder / "ha.stderr.log").open("rb") as log:
        log.seek(max(0, log.seek(0, os.SEEK_END) - 2**18))
        if b"no longer live" in log.read():
            return True
    disks = [f for f in (folder / "disk", folder / "diffdisk") if f.exists()]
    try:  # Lima 2 names the disk `disk`, and Lima 1 `diffdisk`.
        return bool(disks) and not run(("lsof", "-t", *map(str, disks))).split()
    except Failed as why:  # lsof exits 1 with no word when no process holds a file.
        return f"{why}".endswith("failed: ")


def mend(run, healthy=healthy, say=None) -> str:
    vm = mac.found(run)
    if vm is None:
        raise Refused(f"hostbox made no virtual machine {mac.NAME} on this Mac")
    if mac.ours(vm).get("status") == "Running":
        if healthy() or not dead(run):
            return "the virtual machine runs"
        (say or note)("macOS ended the virtual machine: stopping, starting it")
        try:
            run(STOP)
        except Failed:
            run((*STOP[:2], "--force", mac.NAME))
    said = f"limactl start {mac.NAME} says why"
    try:
        mac.step("starting the virtual machine", run, (*mac.START, mac.NAME), said)
    except Failed as why:
        if mac.status(run, mac.NAME) == "Running":
            raise Failed(unbooted(why)) from why
        raise
    return "started the virtual machine"


def unbooted(why: Exception) -> str:
    return (
        f"the virtual machine {mac.NAME} started and never finished booting: "
        f"{mac.console()} says where it stopped. hostbox down, then hostbox up, "
        f"boots it again. ({why})"
    )


def loaded(run) -> bool:
    with suppress(Failed):
        return run(("launchctl", "print", JOB)) is not None
    return False


def add(run) -> None:
    path = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    item = {"Label": LABEL, "RunAtLoad": True, "KeepAlive": True,
            "ProgramArguments": [sys.executable, "-I", "-m", "hostbox.cli.keep"],
            "EnvironmentVariables": path}  # fmt: skip
    if not plist().exists() or plistlib.loads(plist().read_bytes()) != item:
        remove(run)
        plist().parent.mkdir(parents=True, exist_ok=True)
        plist().write_bytes(plistlib.dumps(item))


def load(run) -> None:
    if plist().exists() and not loaded(run):
        run(("launchctl", "bootstrap", DOMAIN, str(plist())))


def unload(run) -> None:
    if loaded(run):
        run(("launchctl", "bootout", JOB))


def remove(run) -> None:
    unload(run)
    plist().unlink(missing_ok=True)


def report(run) -> str:
    if not plist().exists():
        return "Login item: none; hostbox up --at-login starts hostbox at every login."
    if not loaded(run):
        return "Login item: stopped by hostbox down until hostbox up or the next login."
    said = ("Login item: loaded, and holding off idle sleep. A closed lid still sleeps "
            "the Mac unless it has power and an external display: sudo pmset -a "
            "disablesleep 1 stops that, and disablesleep 0 undoes it.")  # fmt: skip
    with suppress(OSError), log().open("rb") as file:
        file.seek(max(0, file.seek(0, os.SEEK_END) - 4096))
        if last := file.read().decode(errors="replace").strip().rpartition("\n")[2]:
            said += f"\nIts last line in {log()}: {last}"
    return said


def note(line: str) -> None:
    (file := log()).parent.mkdir(parents=True, exist_ok=True)
    if file.exists() and file.stat().st_size > 2**20:
        file.replace(file.with_name("hostbox.old.log"))
    with file.open("a") as out:
        out.write(f"{ctime()} {line}\n")


def tick(run, healthy, hold) -> str:
    """A developer hostboxd holds the lock and port 8817, so the VM waits for it."""
    if (pid := holder(dirs().run / "hostboxd.pid")) is not None:
        hold(False)
        return f"a developer hostboxd, pid {pid}, holds this Mac's lock: waiting"
    hold(True)
    return mend(run, healthy)


def keep() -> None:
    said, awake = None, None

    def hold(on: bool) -> None:
        nonlocal awake
        if on and (awake is None or awake.poll() is not None):
            awake = subprocess.Popen(("caffeinate", "-i", "-s", "-w", str(os.getpid())))
        elif not on and awake is not None:
            awake.terminate()
            awake = None

    while True:
        try:
            now = tick(bounded, healthy, hold)
        except (Refused, Failed, OSError, ValueError) as why:
            now = str(why)
        if now != said or now.startswith("started"):
            note(said := now)
        sleep(10)


if __name__ == "__main__":
    try:
        keep()
    except Exception:
        note(traceback.format_exc())
        raise
