import os
import platform
import socket
import sys
from collections import namedtuple
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from hostbox.cli import connect
from hostbox.cli.host import STOPPED, URL, wait_for_hostboxd
from hostbox.client.client import HostboxError
from hostbox.client.hosts import choosing, client_at, save
from hostbox.host import mac
from hostbox.host.box import Failed, strict
from hostbox.host.plan import Refused
from hostbox.host.probe import PORT
from hostbox.host.signed import kept, verify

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


Facts = namedtuple("Facts", "cpus memory machine macos root")


def facts() -> Facts:
    memory = int(strict(("sysctl", "-n", "hw.memsize")))
    machine, macos = platform.machine(), platform.mac_ver()[0]
    return Facts(os.cpu_count() or 1, memory, machine, macos, os.geteuid() == 0)


def shown(argv) -> str:
    if argv[1] in ("create", "start", "copy", "shell"):
        print(f"hostbox: {' '.join(argv[:2])} ...", file=sys.stderr)
    return strict(argv)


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
            save("local", url, answer["token"], install_id)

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
    _: None, args, *, facts=facts, run=shown, taken=taken, ready=None, save=None
) -> int:
    started = monotonic()
    try:
        found = facts()
        if found.root:
            raise Refused(ROOT)
        if args.expose:
            raise Refused(EXPOSE)
        vm = mac.plan(found.cpus, found.memory, found.machine, found.macos)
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
    print(f"Saved this host as local, at {URL}, in {monotonic() - started:.0f} s.")
    print("then: hostbox token create <name>")
    return 0
