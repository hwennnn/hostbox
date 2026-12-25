import json
import os
import platform
import shlex
import shutil
import socket
import subprocess
import sys
from argparse import Namespace
from collections import namedtuple
from contextlib import suppress
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from hostbox.cli import clients, connect, keep, service
from hostbox.cli.commands import show
from hostbox.cli.host import STOPPED, URL, applying, asked, wait_for_hostboxd
from hostbox.cli.terminal import inert
from hostbox.client import keychain
from hostbox.client.client import HostboxError
from hostbox.client.hosts import (
    choosing,
    client_at,
    default,
    load,
    mark,
    on_this_machine,
    plain_loopback,
    same_server,
    saved,
)
from hostbox.dirs import dirs
from hostbox.host import mac, opt
from hostbox.host.box import Failed, strict
from hostbox.host.install import THEN
from hostbox.host.plan import DEFAULT_MACHINE_DISK_GIB as MACHINE_GIB
from hostbox.host.plan import Refused, pool_image_gib
from hostbox.host.probe import PORT
from hostbox.host.signed import kept, verify
from hostbox.host.sparse import vm_disk_line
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
PASSED = ("force", "adopt", "resize", "require_vm", "yes", "measure_dirty_limits")
KEPT = (
    f"The virtual machine {mac.NAME} is stopped and keeps every machine: hostbox up "
    f"starts it, and hostbox host uninstall --purge deletes it."
)

AT_LOGIN = (
    "to keep it up: hostbox up --at-login starts the virtual machine at every login "
    "and holds off idle sleep"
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


def still_paired(install_id: str, url: str) -> bool:
    """A rerun keeps the token local holds, and the machines it made stay in view."""
    try:
        local = load("local")
        if (local["install_id"], local.get("lima")) != (install_id, mac.NAME):
            return False
        with client_at(url, local["token"]) as there:
            there.machines()
    except (HostboxError, OSError, ValueError, KeyError):
        return False
    with choosing():
        mark("local")
    return True


def saver(url: str = URL) -> mac.Saver:
    """The person who ran the install owns this Mac and root in its virtual
    machine, so the install pairs them as the owner, as connect local does."""

    def saved(install_id: str, run: mac.Run) -> None:
        local = connect.saved_or_none("local") or {}
        mine = (local.get("install_id"), local.get("lima")) == (install_id, mac.NAME)
        agent = local["token"] if still_paired(install_id, url) else None
        if agent and connect.live_owner(local):
            return
        args = Namespace(target="local", name="local", machine=None, quiet=True)
        found = (local if mine else {}) | {"address": url, "lima": mac.NAME}

        def root(*words: str) -> tuple[int, str, str]:
            return 0, mac.step("pairing", run, (*mac.SHELL, *words)), ""

        try:
            connect.paired_mac(args, found, root, agent)
        except HostboxError as why:
            raise Failed(f"{why}; is another hostboxd at {url}?") from why

    return saved


def flags(args) -> tuple[str, ...]:
    named = (f"--{name.replace('_', '-')}" for name in PASSED if getattr(args, name))
    sized = ("--pool-gib", str(args.pool_gib)) if args.pool_gib else ()
    if args.pool_gib and args.pool_gib < (least := pool_image_gib(MACHINE_GIB)):
        # Refused here, before a virtual machine exists to refuse it in.
        said = f"a pool of {args.pool_gib} GiB is under the {least} GiB one default"
        raise Refused(f"{said} machine needs: give --pool-gib a larger size")
    dirty = {True: ("--dirty-limits",), False: ("--no-dirty-limits",)}
    runtime = ("--runtime", args.runtime) if args.runtime else ()
    mem = ("--pool-mem-mib", str(args.pool_mem_mib)) if args.pool_mem_mib else ()
    return (*named, *runtime, *sized, *dirty.get(args.dirty_limits, ()), *mem)


def release(source: Path, private: Path, given: str | None) -> tuple[Path, str]:
    if "-linux-arm64." not in source.name:
        raise Refused(f"{source} is not a linux-arm64 tarball, which a Mac's host runs")
    tarball = kept(source, private)
    asked = f"hostbox host install --from {shlex.quote(str(source))}"
    return tarball, verify(tarball, given, asked=asked)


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
        if why := elsewhere("host install"):
            raise Refused(why)
        vm = mac.plan(found.cpus, found.memory, found.machine, found.macos, found.disk)
        with TemporaryDirectory() as private:
            with mac.STEPS("copying and checking the release on this Mac"):
                tarball, digest = release(args.source, Path(private), args.sha256)
            ready = ready or partial(wait_for_hostboxd, URL, LOOK)
            made = partial(mac.make, taken=taken, ready=ready, flags=flags(args))
            status = made(run, vm, tarball, digest, save or saver(), ask=applying)
        if keep.plist().exists():  # It may name a client this install removed.
            keep.add(run)
            keep.load(run)
    except (*STOPPED, ValueError, KeyError) as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    print(status["isolation"])
    if status["runtime"] == "docker":
        print(MAC_LINE)
    print(status["pool"])
    if line := vm_disk_line():
        print(line)
    for line in mac.STEPS.table():
        print(line)
    took = f"{monotonic() - started:.0f} s"
    print(f"Saved this host as local, at {URL}, with its owner credential, in {took}.")
    print(THEN)
    keep.plist().exists() or print(AT_LOGIN)
    return 0


def vm_host() -> str | None:
    """The Lima virtual machine the default host is in, on a Mac that has one."""
    try:
        return (name := default()) and load(name).get("lima")
    except (HostboxError, OSError, ValueError):
        return None


def elsewhere(verb: str, lima: str = mac.NAME) -> str | None:
    """Why a verb that acts on this Mac's virtual machine does not: the environment
    names another server, which the person may take it to act on."""
    named, url = (os.environ.get(f"HOSTBOX_{x}", "").strip() for x in ("HOST", "URL"))
    try:
        if named:
            if load(named).get("lima") == lima:
                return None
        elif not url or same_server(url, at(lima)):
            return None
    except (HostboxError, OSError):
        pass
    name, said = ("HOSTBOX_HOST", named) if named else ("HOSTBOX_URL", url)
    if not named and not plain_loopback(url):
        said = "set to another address"
    return (
        f"hostbox {verb} acts on this Mac's virtual machine {lima}, at {at(lima)}, and "
        f"{name} is {said}; nothing is changed. To act on {lima}, unset {name}"
    )


def at(lima: str) -> str:
    """The address saved for the virtual machine, or the one an install gives it."""
    with suppress(HostboxError, OSError):
        for name in saved():
            if (found := load(name)).get("lima") == lima:
                return found["address"]
    return URL


def up(_: None, args, *, run=keep.bounded, ready=None, healthy=keep.healthy) -> int:
    lima = None if args.runtime else vm_host()
    if not lima or holder(dirs().run / "hostboxd.pid") is not None:
        if args.at_login:
            print("hostbox: --at-login is for a Mac's host", file=sys.stderr)
            return 1
        return service.up(None, args)
    if why := elsewhere("up", lima):
        tell(f"{why}, or give --runtime to start a hostboxd here")
        return 2
    try:
        if args.at_login or keep.plist().exists():  # It names this client's Python.
            keep.add(run)
        keep.mend(run, healthy, tell)
        try:
            (ready or partial(wait_for_hostboxd, URL, LOOK))()
        except Failed as why:
            if not reached(run, lima):
                raise Failed(keep.unbooted(why)) from why
            raise
        keep.load(run)
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    show(args, {"url": URL}, f"hostboxd running on {URL}, in {lima}.")
    if args.at_login and not args.json:
        print("It starts at every login too: hostbox down --at-login stops that.")
    return 0


def reached(run, lima: str) -> bool:
    try:
        run((*mac.SHELL[:-1], lima, "true"))
        return True
    except Failed:
        return False


def selects_daemon(name: str, url: str) -> bool:
    """A lock proves a local daemon exists, not that the caller selected it."""
    try:
        here = (dirs().run / "hostboxd.url").read_text().strip()
        if not plain_loopback(here):
            return False
        if url and (not plain_loopback(url) or not same_server(url, here)):
            return False
        if name:
            selected = load(name)
            return on_this_machine(selected) and same_server(selected["address"], here)
        return bool(url)
    except (HostboxError, OSError, ValueError):
        return False


def down(_: None, args, *, run=strict) -> int:
    """A developer hostboxd on this Mac holds the lock, and goes first."""
    try:
        held = holder(dirs().run / "hostboxd.pid") is not None
    except PermissionError:
        raise  # The CLI reports permission_denied without suggesting a new target.
    except (OSError, ValueError):
        return service.refused()
    lima = vm_host()
    name, url = (os.environ.get(f"HOSTBOX_{k}", "") for k in ("HOST", "URL"))
    if held and (name or url):
        if selects_daemon(name, url):
            return service.down(None, args)
        tell("the selected host does not match this Mac's daemon; nothing stopped")
        return 2
    if lima and (why := elsewhere("down", lima)):
        tell(why)
        return 2
    try:  # First, so no keeper starts the machine behind the owner.
        if lima and keep.plist().exists():
            (keep.remove if args.at_login else keep.unload)(run)
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    if not lima or held:
        return service.down(None, args)
    try:
        if unclean := mac.shut_down(run, lima):
            tell(unclean)
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    later = " It starts again at your next login." if keep.plist().exists() else ""
    show(args, {"stopped": True}, f"{lima} and every machine in it stopped.{later}")
    return 0


def inside(verb: tuple[str, ...], here, look=strict):
    """On a Mac the host is the virtual machine, so a verb that reads the host runs
    there."""

    def run(client, args) -> int:
        if not (lima := vm_host()):
            return here(client, args)
        if why := elsewhere(" ".join(verb), lima):
            tell(why)
            return 2
        flags = [f"--{n}" for n in ("json", "isolation") if getattr(args, n, False)]
        argv = [*mac.SHELL[:-1], lima, "sudo", "hostbox", *verb, *flags]
        doctor, asked = verb == ("doctor",), getattr(args, "json", False)
        piped = subprocess.PIPE if doctor and asked else None
        try:
            done = subprocess.run(argv, check=False, stdout=piped, text=True)
            if doctor and not flags and (line := vm_disk_line()):
                print(line)  # The Mac's own disk, which nothing in the VM can see.
            asked or print(keep.report(look))
            if doctor and asked:  # The Mac's own MCP clients, which the VM's sudo
                print(with_clients(done.stdout))  # leaves out.
            elif doctor:
                print(f"\nClients:\n{clients.text(clients.looked())}")
            return done.returncode
        except OSError as why:
            tell(f"{why}; this runs in {lima}, through Lima")
            return 1

    return run


def with_clients(said: str) -> str:
    """The VM's report as it is when it is not JSON, such as a line that says why."""
    try:
        found = json.loads(said)
    except ValueError:
        found = None
    if not isinstance(found, dict):
        return said.removesuffix("\n")
    return json.dumps(found | {"clients": clients.looked()}, indent=2)


def tell(why: object) -> None:
    """A refusal, on its one line, with no control character it quotes."""
    print(inert(f"hostbox: {why}"), file=sys.stderr)


def uninstall(_: None, args, *, run=strict) -> int:
    try:
        if os.geteuid() == 0:
            raise Refused(ROOT)
        if why := elsewhere("host uninstall"):
            raise Refused(why)
        lima = shutil.which("limactl") or not opt.installed()
        there = mac.found(run) if lima else None
        if there is None and not (args.purge and opt.installed()):
            raise Refused(f"hostbox made no virtual machine {mac.NAME} on this Mac")
        if there is not None:
            mac.ours(there, checked=False)
            keep.remove(run)
        if not args.purge:
            if unclean := mac.shut_down(run):
                tell(unclean)
            print(KEPT)
            return 0
        typed = args.confirm
        if typed is None and sys.stdin.isatty():
            typed = asked(f"This deletes every machine. Type {mac.NAME} to go on: ")
        if typed != mac.NAME:
            raise Refused(f"--purge needs {mac.NAME} typed, or --confirm {mac.NAME}")
        if there is not None:
            run(("limactl", "delete", "--force", mac.NAME))
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    forget()
    vm = f"the virtual machine {mac.NAME} and its machines, and " if there else ""
    print(f"hostbox is removed: {vm}its client.")
    opt.remove()
    return 0


def forget() -> None:
    with choosing():
        for name in saved():
            if (found := load(name)).get("lima") == mac.NAME:
                for place in connect.credentials(found):
                    keychain.forget(place)
                (Path.home() / ".hostbox/hosts" / f"{name}.toml").unlink()
        if default() is None:
            (Path.home() / ".hostbox/hosts/.default").unlink(missing_ok=True)
    if not saved():
        (Path.home() / ".hostbox/hosts/.lock").unlink(missing_ok=True)
        with suppress(OSError):
            (Path.home() / ".hostbox/hosts").rmdir()
            (Path.home() / ".hostbox").rmdir()
