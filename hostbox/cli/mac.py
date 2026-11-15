import os
import platform
import shutil
import socket
import subprocess
import sys
from collections import namedtuple
from contextlib import suppress
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from hostbox.cli import connect, service
from hostbox.cli.commands import show
from hostbox.cli.host import STOPPED, URL, asked, wait_for_hostboxd
from hostbox.client.client import HostboxError
from hostbox.client.hosts import choosing, client_at, default, load, mark, save, saved
from hostbox.dirs import dirs
from hostbox.host import mac
from hostbox.host.box import Failed, strict
from hostbox.host.install import THEN
from hostbox.host.plan import Refused
from hostbox.host.probe import PORT
from hostbox.host.signed import kept, verify
from hostbox.lock import holder

MAC_LINE = (
    "This host is a virtual machine that hostbox made on your Mac. "
    "It holds none of your Mac's files, and nothing else runs in it."
)
ROOT = "on a Mac this runs without sudo: what it makes lives under your home"
EXPOSE = f"--expose is for a Linux host in a tailnet; a Mac's host is at {URL}"
LOOK = (
    f"look at limactl shell {mac.NAME} sudo journalctl -u hostboxd, and at "
    f"~/.lima/{mac.NAME}/ha.stderr.log for the port forward"
)
PASSED = ("force", "adopt", "resize", "require_vm")
KEPT = (
    f"The virtual machine {mac.NAME} is stopped and keeps every machine: hostbox up "
    f"starts it, and hostbox host uninstall --purge deletes it."
)


Facts = namedtuple("Facts", "cpus memory machine macos root disk", defaults=(0,))


def facts() -> Facts:
    memory = int(strict(("sysctl", "-n", "hw.memsize")))
    machine, macos = platform.machine(), platform.mac_ver()[0]
    free = shutil.disk_usage(Path.home()).free
    return Facts(os.cpu_count() or 1, memory, machine, macos, os.geteuid() == 0, free)


def taken(port: int = PORT) -> str | None:
    with socket.socket() as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", port)):
            return None
    try:
        said = strict(("lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"))
    except Failed:
        return "something"
    fields = {line[0]: line[1:] for line in said.splitlines() if line}
    return f"{fields.get('c', 'something')} (pid {fields.get('p', '?')})"


def saver(url: str = URL) -> mac.Saver:
    def saved(code: str, install_id: str) -> None:
        try:
            with client_at(url) as there:
                answer = connect.paired(there, code, None)
        except HostboxError as why:
            raise Failed(f"{why}; is another hostboxd at {url}?") from why
        if answer["installId"] != install_id:
            raise Failed(f"another hostboxd answers at {url}; stop it")
        with choosing():
            save("local", url, answer["token"], install_id, lima=mac.NAME)
            mark("local")

    return saved


def flags(args) -> tuple[str, ...]:
    named = (f"--{name.replace('_', '-')}" for name in PASSED if getattr(args, name))
    return (*named, *(("--runtime", args.runtime) if args.runtime else ()))


def release(source: Path, private: Path, given: str | None) -> tuple[Path, str]:
    if "-linux-arm64." not in source.name:
        raise Refused(f"{source} is not a linux-arm64 tarball, which a Mac's host runs")
    tarball = kept(source, private)
    return tarball, verify(tarball, given)


def install(
    _: None, args, *, facts=facts, run=strict, taken=taken, ready=None, save=None
) -> int:
    started = monotonic()
    try:
        found = facts()
        if found.root:
            raise Refused(ROOT)
        if args.expose:
            raise Refused(EXPOSE)
        vm = mac.plan(found.cpus, found.memory, found.machine, found.macos, found.disk)
        with TemporaryDirectory() as private:
            tarball, digest = release(args.source, Path(private), args.sha256)
            ready = ready or partial(wait_for_hostboxd, URL, LOOK)
            made = partial(mac.make, taken=taken, ready=ready, flags=flags(args))
            status = made(run, vm, tarball, digest, save or saver())
    except (*STOPPED, ValueError, KeyError) as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    print(status["isolation"])
    if status["runtime"] == "docker":
        print(MAC_LINE)
    print(status["pool"])
    print(f"Saved this host as local, at {URL}, in {monotonic() - started:.0f} s.")
    print(THEN)
    return 0


def vm_host() -> str | None:
    """The Lima virtual machine the default host is in, on a Mac that has one."""
    try:
        return (name := default()) and load(name).get("lima")
    except (HostboxError, OSError, ValueError):
        return None


def up(_: None, args, *, run=strict, ready=None) -> int:
    lima = None if args.runtime else vm_host()
    if not lima or holder(dirs().run / "hostboxd.pid") is not None:
        return service.up(None, args)
    left = f"limactl start {lima} says why"
    try:
        mac.step("starting the virtual machine", run, mac.START + (lima,), left)
        (ready or partial(wait_for_hostboxd, URL, LOOK))()
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    show(args, {"url": URL}, f"hostboxd running on {URL}, in {lima}.")
    return 0


def down(_: None, args, *, run=strict) -> int:
    """A developer hostboxd on this Mac holds the lock, and goes first."""
    lima = vm_host()
    if not lima or holder(dirs().run / "hostboxd.pid") is not None:
        return service.down(None, args)
    try:
        mac.step("stopping the virtual machine", run, ("limactl", "stop", lima), "")
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    show(args, {"stopped": True}, f"{lima} and every machine in it stopped.")
    return 0


def inside(verb: tuple[str, ...], here):
    """On a Mac the host is the virtual machine, so a verb that reads the host runs
    there."""

    def run(client, args) -> int:
        if not (lima := vm_host()):
            return here(client, args)
        flags = [f"--{n}" for n in ("json", "isolation") if getattr(args, n, False)]
        argv = [*mac.SHELL[:-1], lima, "sudo", "hostbox", *verb, *flags]
        try:
            return subprocess.run(argv, check=False).returncode
        except OSError as why:
            print(f"hostbox: {why}; this runs in {lima}, through Lima", file=sys.stderr)
            return 1

    return run


def uninstall(_: None, args, *, run=strict) -> int:
    try:
        if os.geteuid() == 0:
            raise Refused(ROOT)
        if (there := mac.found(run)) is None:
            raise Refused(f"hostbox made no virtual machine {mac.NAME} on this Mac")
        mac.ours(there, checked=False)
        if not args.purge:
            mac.step("stopping the virtual machine", run, ("limactl", "stop", mac.NAME))
            print(KEPT)
            return 0
        typed = args.confirm
        if typed is None and sys.stdin.isatty():
            typed = asked(f"This deletes every machine. Type {mac.NAME} to go on: ")
        if typed != mac.NAME:
            raise Refused(f"--purge needs {mac.NAME} typed, or --confirm {mac.NAME}")
        run(("limactl", "delete", "--force", mac.NAME))
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    forget()
    print(f"hostbox is removed: the virtual machine {mac.NAME} and its machines.")
    return 0


def forget() -> None:
    with choosing():
        for name in saved():
            if load(name).get("lima") == mac.NAME:
                (Path.home() / ".hostbox/hosts" / f"{name}.toml").unlink()
        if default() is None:
            (Path.home() / ".hostbox/hosts/.default").unlink(missing_ok=True)
    if not saved():
        (Path.home() / ".hostbox/hosts/.lock").unlink(missing_ok=True)
        with suppress(OSError):
            (Path.home() / ".hostbox/hosts").rmdir()
            (Path.home() / ".hostbox").rmdir()
