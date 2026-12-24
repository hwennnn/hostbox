"""Prepare a Linux host for macOS users."""

import json
import re
import sys
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from hostbox.host import opt
from hostbox.host.box import Failed, strict
from hostbox.host.plan import Refused
from hostbox.host.probe import PORT
from hostbox.host.steps import Steps
from hostbox.runtime.uid_claims import configured

NAME = "hostbox"
GIB = 2**30
CLIENT = "--client still works, to reach a host elsewhere"
MADE = "hostbox host install made this virtual machine, and it is the host.\n"
GUEST = "/tmp/"
LIST = ("limactl", "list", "--format", "json")
NEEDS_YES = "off a terminal this needs --yes"
SHELL = ("limactl", "shell", "--workdir", "/", NAME)
STATUS = ("sudo", "hostbox", "host", "status")
START = ("limactl", "start", "--tty=false")
NOTHING = "Nothing was made"
LEFT = (
    f"The virtual machine {NAME} stays: hostbox host install again finishes it, "
    f"and limactl delete {NAME} removes it"
)
NOBLE = "https://cloud-images.ubuntu.com/releases/noble/release-20260926"
IMAGE = {
    "location": f"{NOBLE}/ubuntu-24.04-server-cloudimg-arm64.img",
    "arch": "aarch64",
    "digest": "sha256:1d6bffe64b848468ac97f821d369a4846d983de1800ccf6b5ec8853e85cefc55",
}
IMAGE_MIB = 591  # Ubuntu's listing of IMAGE's folder: how far a fetch of it has got.
# Off a terminal Lima shows no progress: it writes a fetch to a file of its cache.
CACHE = "Library/Caches/lima/download/by-url-sha256"
FIRST, END = configured({}).first, configured({}).last + 1
MOVE = f"""#!/bin/sh
set -eu
for file in /etc/subuid /etc/subgid; do
  [ -f "$file" ] || continue
  awk -F: -v OFS=: -v user='{{{{.User}}}}' \\
    '$1 == user && $2 < {END} && $2 + $3 > {FIRST} {{ $2 = {END} }} 1' \\
    "$file" > "$file.hostbox"
  cat "$file.hostbox" > "$file"
  rm "$file.hostbox"
done
"""
# Lima gives each boot a new cloud-init instance-id, for which cloud-init would
# make new host keys, and a Mac's owner credential is pinned to the ed25519 one.
KEEP_KEYS = (
    "printf 'ssh_deletekeys: false\\n' > "
    "/etc/cloud/cloud.cfg.d/99-hostbox-keep-host-keys.cfg"
)

LOOPBACK = {"guestIP": "127.0.0.1", "hostIP": "127.0.0.1", "proto": "tcp"}
REST = {"guestIP": "0.0.0.0", "guestIPMustBeZero": False, "proto": "any"}
FORWARDS = [LOOPBACK | {"guestPort": PORT, "hostPort": PORT}, REST | {"ignore": True}]

# How long the guest's own shutdown gets, which stops every machine first, and how
# long when the word to shut down did not get in.
SHUTDOWN_SECONDS, UNHEARD_SECONDS = 120, 10

# Each step of the install on this Mac, and those of the installer inside, it heard.
QUIET_SECONDS = 10
STEPS = Steps(still=QUIET_SECONDS)
BEGUN = re.compile(r"hostbox: (.+) \.\.\.")
TOOK = re.compile(r"hostbox: (.+) took (\d+) s")
LIMA_SAID = re.compile(r'level=\w+ msg="((?:[^"\\]|\\.)*)"')

type Run = Callable[..., str]
type Saver = Callable[[str, Run], None]


@dataclass(frozen=True)
class Vm:
    cpus: int
    memory_gib: int
    disk_gib: int = 30


def plan(cpus: int, memory_bytes: int, machine: str, macos: str, disk=0) -> Vm:
    if machine != "arm64":
        raise Refused(f"an Intel Mac is not a host; {CLIENT}")
    if (*map(int, re.findall(r"\d+", macos)[:2]), 0)[:2] < (13, 5):
        raise Refused(f"macOS {macos} is not a host: Lima's vz needs 13.5; {CLIENT}")
    memory_gib = min(16, max(4, memory_bytes // 4 // GIB))
    return Vm(max(1, cpus // 2), memory_gib, min(100, max(30, disk // 2 // GIB)))


def template(vm: Vm, nested: bool) -> str:
    config = {
        "vmType": "vz", "arch": "aarch64", "images": [IMAGE], "cpus": vm.cpus,
        "memory": f"{vm.memory_gib}GiB", "disk": f"{vm.disk_gib}GiB", "mounts": [],
        "nestedVirtualization": nested,
        "containerd": {"system": False, "user": False},
        "ssh": {"loadDotSSHPubKeys": False},
        "portForwards": FORWARDS,
        "provision": [
            {"mode": "system", "script": MOVE},
            {"mode": "system", "script": f"#!/bin/sh\n{KEEP_KEYS}\n"},
        ],
        "message": MADE,
    }  # fmt: skip
    return json.dumps(config, indent=2)


def passed(line: str) -> None:
    """A line limactl or the installer inside wrote on stderr, as it comes."""
    STEPS.heard()
    if took := TOOK.fullmatch(line):
        STEPS.inside(took[1], int(took[2]))
    elif begun := BEGUN.fullmatch(line):
        STEPS.begun(begun[1])
    lima = LIMA_SAID.search(line)
    print(f"hostbox:   {lima[1]}" if lima else line, file=sys.stderr, flush=True)


def fetched(folder: Path, pattern: str, of_mib: int = 0) -> Callable[[], str]:
    """How much of a file that a fetch writes there is written."""

    def said() -> str:
        try:
            found = [p.stat() for p in folder.glob(pattern)]
        except OSError:  # The fetch ended between the glob and the stat.
            return ""
        # A killed fetch leaves its file: the one written last is the one growing.
        last = max((file.st_mtime_ns for file in found), default=None)
        newest = [file.st_size for file in found if file.st_mtime_ns == last]
        if len(newest) != 1:
            return ""
        mib = f"{newest[0] // 2**20} MiB" + (f" of {of_mib} MiB" if of_mib else "")
        return f"{mib} fetched"

    return said


def image_fetched() -> Callable[[], str]:
    import hashlib  # Every command on a Mac imports this module.

    key = hashlib.sha256(IMAGE["location"].encode()).hexdigest()
    return fetched(Path.home() / CACHE / key, "data.tmp.*", IMAGE_MIB)


def step(
    name: str, run: Run, argv: Sequence[str], left: str = LEFT, streamed=False,
    progress: Callable[[], str] = lambda: "",
) -> str:  # fmt: skip
    try:
        with STEPS(name, progress):
            heard = streamed if callable(streamed) else passed
            return run(argv, heard=heard) if streamed else bounded(run, argv)
    except Failed as why:
        raise Failed(f"{name} failed: {why}. {left}".rstrip(". "), why.out) from why


def bounded(run: Run, argv: Sequence[str]) -> str:
    """Short shutdown probes, with longer deadlines for stop and install work."""
    if run is strict and argv[0] == "limactl":
        if argv[1] == "list" or tuple(argv[-2:]) == ("systemctl", "poweroff"):
            return strict(argv, timeout=15)
        if argv[1] in ("shell", "stop"):
            return strict(argv, timeout=300)
    return run(argv)


def found(run: Run) -> dict | None:
    said = step("listing Lima's virtual machines", run, LIST, NOTHING)
    vms = (json.loads(line) for line in said.splitlines() if line.strip())
    return next((vm for vm in vms if vm.get("name") == NAME), None)


def status(run: Run, name: str) -> str | None:
    vms = (json.loads(line) for line in bounded(run, LIST).splitlines() if line.strip())
    return next((vm.get("status") for vm in vms if vm.get("name") == name), None)


def shut_down(run: Run, name: str = NAME, pause: Callable = sleep) -> str | None:
    """The guest shuts itself down, so its filesystems are unmounted before the
    virtual machine ends: limactl stop ends one still busy after 30 seconds. What to
    say when it did not, and Lima ended it."""
    with STEPS(f"shutting down the virtual machine {name}"):
        why = asked_to_stop(run, name, pause)
    if why is None:
        return None
    step("stopping the virtual machine", run, ("limactl", "stop", name), "")
    return (
        f"the virtual machine {name} did not shut down cleanly: it {why}, so Lima "
        f"ended it. If hostbox up then fails, {console(name)} says why"
    )


def asked_to_stop(run: Run, name: str, pause: Callable) -> str | None:
    """None once it is stopped, or why it is not."""
    if status(run, name) == "Stopped":
        return None
    wait, why = SHUTDOWN_SECONDS, f"still ran {SHUTDOWN_SECONDS} seconds later"
    try:
        bounded(run, (*SHELL[:-1], name, "sudo", "systemctl", "poweroff"))
    except Failed as failed:  # The shutdown may also have cut this very line.
        wait, why = UNHEARD_SECONDS, f"could not be asked ({failed})"
    deadline = monotonic() + wait
    while monotonic() < deadline:
        if status(run, name) == "Stopped":
            return None
        pause(1)
    return why


def console(name: str = NAME) -> str:
    return f"the end of ~/.lima/{name}/serialv.log"


def created(run: Run, vm: Vm) -> None:
    making = STEPS(f"making the virtual machine {NAME}", image_fetched())
    with making, TemporaryDirectory() as folder:
        path = Path(folder) / f"{NAME}.yaml"
        for nested in (True, False):
            path.write_text(template(vm, nested))
            try:
                run(("limactl", "create", "--tty=false", f"--name={NAME}", str(path)))
                return
            except Failed as why:
                refused = why
    raise Failed(f"creating the virtual machine failed: {refused}")


def ours(vm: dict, checked: bool = True) -> dict:
    config = vm.get("config") or {}
    if config.get("message") != MADE:
        raise Refused(
            f"hostbox did not make the Lima virtual machine {NAME}; move it away first"
        )
    if not checked:
        return vm
    if config.get("mounts"):
        raise Refused(
            f"Lima's own config in ~/.lima/_config gave the virtual machine {NAME} "
            f"the Mac's folders. {LEFT}"
        )
    # Lima puts its own config's forwards first, and the first rule to match wins.
    rules = config.get("portForwards") or []
    same = len(rules) == len(FORWARDS) and all(
        want.items() <= rule.items() for want, rule in zip(FORWARDS, rules, strict=True)
    )
    if not same or (config.get("ssh") or {}).get("loadDotSSHPubKeys") is not False:
        raise Refused(
            f"Lima's own config in ~/.lima/_config changed which ports the virtual "
            f"machine {NAME} forwards or gave it the Mac's SSH keys. {LEFT}"
        )
    return vm


def handover(work: str, tarball: str, digest: str, flags=()) -> list[tuple]:
    """install.sh's steps after its checks, the same argvs."""
    venv = f"{work}/venv"
    return [
        ("tar", "--no-same-owner", "--no-same-permissions", "-xzf", tarball,
         "-C", work, "--strip-components=1"),
        (f"{work}/uv", "venv", "--quiet", "--cache-dir", f"{work}/cache", "--python",
         f"{work}/python/bin/python3", venv),
        (f"{work}/uv", "pip", "install", "--quiet", "--cache-dir", f"{work}/cache",
         "--python", f"{venv}/bin/python", "--no-index", "--find-links",
         f"{work}/wheels", "hostbox"),
        (f"{venv}/bin/hostbox", "host", "install", "--from", tarball,
         "--sha256", digest, *flags),
    ]  # fmt: skip


HANDOVER = (
    "unpacking the release", "making the venv", "installing the wheels",
    "installing hostbox in it",
)  # fmt: skip


def installed(run: Run, argv: tuple, ask: Callable[[], bool]) -> str:
    """The installer inside has no terminal. A question it could not ask is asked
    here, after what it showed, and a yes runs it again with --yes."""
    held = []

    def heard(line: str) -> None:
        held.append(line) if held or line == f"hostbox: {NEEDS_YES}" else passed(line)

    try:
        return step(HANDOVER[-1], run, argv, streamed=heard)
    except Failed as why:
        if not held:
            raise
        print(why.out, end="", flush=True)
    if not ask():
        raise Refused("nothing is changed")
    return step(HANDOVER[-1], run, (*argv, "--yes"), streamed=True)


def bootstrap(
    run: Run, tarball: Path, digest: str, flags: Sequence[str], ask=lambda: False
) -> None:
    copy = ("limactl", "copy", str(tarball), f"{NAME}:{GUEST}")
    step("copying the release in", run, copy)
    folder = ("sudo", "mktemp", "-d", f"{GUEST}hostbox.XXXXXXXX")
    work = step("making a root-only folder", run, (*SHELL, *folder)).strip()
    if not re.fullmatch(rf"{GUEST}hostbox\.\w{{8}}", work):
        raise Failed(f"making a root-only folder failed: mktemp said {work!r}. {LEFT}")
    kept, check = f"{work}/{tarball.name}", "checking the release in it"
    try:
        copy = (*SHELL, "sudo", "cp", f"{GUEST}{tarball.name}", kept)
        step("copying it to the root-only folder", run, copy)
        said = step(check, run, (*SHELL, "sudo", "sha256sum", kept))
        if said.split()[:1] != [digest]:
            raise Failed(f"{check} failed: the copy is not {digest}. {LEFT}")
        own = handover(work, kept, digest, ("--dedicated", *flags))
        steps = zip(HANDOVER, own, strict=True)
        for name, argv in steps:
            last, argv = name == HANDOVER[-1], (*SHELL, "sudo", *argv)
            said = installed(run, argv, ask) if last else step(name, run, argv)
            if last:
                for line in said.splitlines():
                    if line.startswith(("Self-test passed:", "Self-test skipped:")):
                        print(line)
    finally:
        with suppress(Failed), STEPS("removing the copies of the release"):
            remove = (*SHELL, "sudo", "rm", "-rf", work, f"{GUEST}{tarball.name}")
            bounded(run, remove)


def lima_1(said: str) -> bool:
    return tuple(map(int, re.findall(r"\d+", said)[:1])) >= (1,)


def limactl(run: Run) -> str:
    """No limactl 1.0 or newer on PATH: the Lima this release pins."""
    with suppress(Failed), STEPS("finding limactl"):
        if lima_1(said := run(("limactl", "--version"))):
            return said
    got = fetched(opt.folder(), f".lima.*/{opt.ARCHIVE}")
    step(
        f"fetching Lima {opt.VERSION}", lambda _: opt.fetch(run), (), NOTHING,
        progress=got,
    )  # fmt: skip
    said = step("running the Lima it fetched", run, ("limactl", "--version"), NOTHING)
    if not lima_1(said):
        raise Refused(f"hostbox needs Lima 1.0 or newer, and found {said.strip()}")
    return said


def make(
    run: Run, vm: Vm, tarball: Path, digest: str, save: Saver, *,
    taken: Callable[[], str | None], ready: Callable[[], None],
    flags: Sequence[str] = (), ask: Callable[[], bool] = lambda: False,
) -> dict:  # fmt: skip
    limactl(run)
    there = found(run)
    if (there is None or ours(there)["status"] != "Running") and (who := taken()):
        raise Refused(
            f"{who} already listens on 127.0.0.1:{PORT} on this Mac, so Lima cannot "
            f"forward it and pairing would reach it: stop it (hostbox down stops a "
            f"developer hostboxd, limactl stop another Lima virtual machine). {NOTHING}"
        )
    starting = "starting the virtual machine"
    if there is None:
        created(run, vm)
        there, starting = found(run), f"fetching the Ubuntu image and {starting}"
    if there is None:
        raise Failed(f"Lima made no virtual machine {NAME}. {NOTHING}")
    if ours(there)["status"] != "Running":
        step(starting, run, (*START, NAME), streamed=True, progress=image_fetched())
    keep = (*SHELL, "sudo", "sh", "-c", KEEP_KEYS)
    step("keeping the SSH host key across boots", run, keep)
    bootstrap(run, tarball, digest, flags, ask)
    with STEPS("waiting for hostboxd"):
        ready()
    status = json.loads(step("reading the install", run, (*SHELL, *STATUS, "--json")))
    lines = step("reading the pool", run, (*SHELL, *STATUS)).splitlines()
    status["pool"] = next((x for x in lines if x.startswith("Pool: ")), "")
    try:
        save(status["installId"], run)
    except (Failed, OSError, ValueError) as why:
        raise Failed(f"saving the host local failed: {why}. {LEFT}") from why
    return status
