import io
import os
import shlex
import socket
import subprocess
import sys
import tarfile
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from time import monotonic, sleep
from typing import TextIO
from uuid import uuid4

from hostbox.cli import expose
from hostbox.cli.commands import show
from hostbox.cli.service import POLL_SECONDS, answers, moving
from hostbox.cli.terminal import inert
from hostbox.client.client import Client, HostboxError, daemon_identity
from hostbox.daemon import CannotStart, store_at
from hostbox.dirs import INSTALL, Dirs, dirs
from hostbox.host import debian, dirty, docker_ce
from hostbox.host import install as host
from hostbox.host import self_test as proof
from hostbox.host.box import Box, Failed, read, strict
from hostbox.host.checks import Report, Verdict, report, short_line
from hostbox.host.install import INSTALL_ID, TOKEN, Options
from hostbox.host.mac import NEEDS_YES
from hostbox.host.own import HOST_SIGNERS, provisional
from hostbox.host.plan import Pool, Refused, pool_description
from hostbox.host.probe import PORT, probe, sampled
from hostbox.host.release import Release, unpack
from hostbox.host.signed import kept, verify
from hostbox.host.units import REFUSED
from hostbox.host.working import left as work_left
from hostbox.host.working import sweep, working
from hostbox.store.evidence import SELF_TEST_PREFIX

URL = f"http://127.0.0.1:{PORT}"
READY_SECONDS = 30
SELF_TEST = {"cmd": "uname -a", "timeoutSeconds": 30}


STOPPED = (Refused, Failed, OSError)


def as_root() -> None:
    if os.geteuid() != 0:
        raise Refused("this takes root on this host, so try sudo")


def wait_for_hostboxd(
    url: str = URL, hint: str = "try journalctl -u hostboxd", seconds=READY_SECONDS
) -> None:
    client, deadline = Client(url, None), monotonic() + seconds
    while (left := deadline - monotonic()) > 0:
        try:
            client.request("GET", "/healthz", budget=0, timeout=left)
            return
        except HostboxError:
            sleep(max(0, min(POLL_SECONDS, deadline - monotonic())))
    raise Failed(f"hostboxd did not answer at {url}; {hint}")


def exposed(config: Path) -> None:
    try:
        expose.expose(config)
    except (expose.CannotExpose, OSError) as why:
        print(inert(f"hostbox: {why}; the connect line uses SSH"), file=sys.stderr)


def target() -> Box:
    return Box(ready=wait_for_hostboxd, expose=exposed)


def owner(box: Box) -> Client:
    where = Dirs(*(box.at(str(path)) for path in INSTALL))
    found = daemon_identity(where)
    if not found:
        raise OSError("cannot verify the installed daemon. Check hostbox host status")
    token = read(box, TOKEN)
    if not token or daemon_identity(where) != found:
        raise OSError("cannot verify installed credentials. Check hostbox host status")
    return Client(found[0], token)


def held(box: Box) -> int | None:
    """What running machines reserve of the pool's memory, or None with no answer."""
    try:
        with closing(owner(box)) as client:
            pool = client.request("GET", "/v1/pool", budget=0, timeout=5)
            return pool["slots"]["memReservedMiB"]
    except (HostboxError, OSError, KeyError, TypeError):
        return None


def accepted(client: Client, existing: bool) -> dict | None:
    """hostboxd judges its own pool: with failFast a create that gets no slot now
    makes nothing. A refusal while nothing holds a slot is not a full pool."""
    body = {
        "templateId": "base", "persistentDiskGiB": 1, "failFast": True,
        "name": f"{SELF_TEST_PREFIX}{uuid4().hex}", "deleteAfterSeconds": 300,
    }  # fmt: skip
    deadline = monotonic() + READY_SECONDS
    while True:
        try:
            return client.create(body)
        except HostboxError as why:
            if why.code not in ("quota_exceeded", "no_capacity"):
                raise
            slots, late = client.pool()["slots"], monotonic() >= deadline
            disk = why.code == "quota_exceeded"
            if disk or slots["held"]:
                if not existing:
                    room = "1 GiB of disk budget" if disk else "one slot"
                    raise Failed(
                        "the self-test needs capacity; the install is in place; "
                        f"free {room}, then run the same install command again"
                    ) from why
                held = f"{slots['held']} of {slots['maxInstances']} slots are held"
                room = "" if disk else f": {held}"
                print(f"Self-test skipped: {why.message}{room}")
                return None
            if late and existing and client.operations(state="running"):
                print(f"Self-test skipped: {why.message}: work ahead is being made")
                return None
            if late:
                said = "the self-test got no slot though nothing holds one"
                raise Failed(f"{said}; try journalctl -u hostboxd") from why
            sleep(1)


def self_test(client: Client, *, existing: bool = False) -> bool:
    made = accepted(client, existing)
    if made is None:
        return False
    machine_id = made["machineId"]
    try:
        machine = client.settle(made, seconds=READY_SECONDS)
        if machine["state"] != "running" or "machineId" in machine:
            raise Failed(
                "the self-test machine did not start; try journalctl -u hostboxd"
            )
        answer = client.exec(machine_id, SELF_TEST)
        if answer.get("exitCode") != 0 or answer.get("timedOut"):
            raise Failed(f"the self-test failed: {answer}")
    finally:
        failure = f"{sys.exception()}; " if sys.exception() else ""
        try:
            deleted = client.settle(
                client.delete(machine_id, confirm=machine_id), seconds=READY_SECONDS
            )
        except HostboxError as why:
            raise Failed(
                f"{failure}self-test cleanup failed: {why}; "
                f"check machine {machine_id} on the host under test before deleting it"
            ) from why
        if deleted["state"] != "deleted":
            raise Failed(
                f"{failure}self-test cleanup did not finish; "
                f"check machine {machine_id} on the host under test before deleting it"
            )
    print(f"Self-test passed: a new machine ran {SELF_TEST['cmd']}, and is deleted.")
    return True


def may_skip(box: Box) -> bool:
    """Whether this host has run a command in a guest: a version here passed, or
    the store holds an exec that ended well. A guest that only runs proves less."""
    passed = any(proof.passed(box, home.name) for home in host.homes(box))
    return passed or proof.ran_guest(box)


def tested(box: Box, version: str, existing: bool) -> None:
    before = proof.result(box, version)
    proof.save(box, version, b"pending\n")
    with box.steps("running the self-test"):
        passed = self_test(owner(box), existing=existing)
    proof.save(box, version, b"passed\n" if passed else before)


@contextmanager
def checked(
    box: Box, source: Path, given: str | None, verb: str
) -> Iterator[tuple[Path, Path, str]]:
    with working(box, source) as private:
        tarball = kept(source, private)
        asked = f"sudo hostbox host {verb} --from {shlex.quote(str(source))}"
        digest = verify(tarball, given, host=box.at(HOST_SIGNERS), asked=asked)
        with tarfile.open(tarball) as packed:
            packed.extractall(private / "tree", filter="data")
        yield next((private / "tree").glob("**/manifest.json")).parent, tarball, digest


def address() -> str:
    try:
        return strict(("hostname", "-I")).split()[0]
    except (Failed, IndexError):
        return socket.gethostname()


def noted(found: Report) -> None:
    for finding in found.findings:
        if finding.verdict in (Verdict.NOTE, Verdict.WARN):
            print(f"{finding.check}: {finding.said}")


def tty(path: str = "/dev/tty") -> TextIO | None:
    """A terminal cannot seek, so it is two streams, one to read and one to write."""
    with suppress(OSError):
        pair = io.BufferedRWPair(io.FileIO(path), io.FileIO(path, "w"))
        return io.TextIOWrapper(pair, write_through=True)


def agreed(yes: bool, terminal: Callable[[], TextIO | None] = tty):
    """The installer is often piped into sh, so it asks on the terminal, not stdin."""

    def confirm(lines: list[str]) -> bool:
        print("\n".join(lines), flush=True)
        if yes or (answers := terminal()) is None:
            if not yes:
                said = "no terminal to ask on: run it again with --yes to go on"
                print(inert(f"hostbox: {said}"), file=sys.stderr)
            return yes
        with closing(answers):
            print("Continue? [y/N] ", end="", file=answers, flush=True)
            return answers.readline().strip().lower() in ("y", "yes")

    return confirm


def install(_: None, args) -> int:
    if getattr(args, "purge", False):  # the release's installer, after an uninstall
        return uninstall(None, args)
    box, facts = target(), sampled(probe(), os.environ.get("HOSTBOX_MEMINFO", ""))
    options = Options(
        force=args.force, adopt=args.adopt, resize=args.resize,
        expose=args.expose, require_vm=args.require_vm, runtime=args.runtime,
        dedicated=args.dedicated, pool_gib=args.pool_gib,
        dirty_limits=args.dirty_limits, mem_mib=args.pool_mem_mib,
        measure_dirty_limits=args.measure_dirty_limits,
    )  # fmt: skip
    first, done = not read(box, INSTALL_ID).strip() or provisional(box), None
    try:
        previous = host.installed_version(box)
        with checked(box, args.source, args.sha256, "install") as (folder, _, _):
            existing = may_skip(box)
            release = Release.at(folder)
            asked = resize_confirmed(box, facts, args.yes)
            done = host.install(box, release, facts, options, agreed(args.yes), asked)
        if (
            done.changed
            or previous != release.version
            or not proof.passed(box, release.version)
        ):
            tested(box, release.version, existing)
    except (*STOPPED, KeyboardInterrupt) as why:
        print(inert(f"hostbox: {str(why) or 'interrupted'}"), file=sys.stderr)
        stopped = first and not done
        for line in host.part_way(box, socket.gethostname()) if stopped else ():
            print(line, file=sys.stderr)
        return 130 if isinstance(why, KeyboardInterrupt) else 1
    noted(report(done.facts))
    print(f"Pool: {host.saved_pool_line(box, done.facts)}.")
    print(done.statement)
    limits = box.at(dirty.FILE)
    kept = limits.read_text() if limits.exists() else ""
    if line := dirty.done_line(done.facts, done.changed, kept):
        print(line)
    for line in box.steps.table():
        print(line)
    user = os.environ.get("SUDO_USER", "root")

    def pair() -> str:
        return owner(box).make_pair_code()["code"]

    try:
        print(host.connect_lines(done.url, user, address(), sys.stdout.isatty(), pair))
    except (OSError, HostboxError) as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    return 0


def upgrade(_: None, args) -> int:
    box = target()
    try:
        as_root()
        if args.rollback:
            sweep(box)
            print(f"Back on {host.rollback(box, agreed(args.yes))}.")
            return 0
        if args.source is None:
            raise Refused("say which release: --from RELEASE, or --rollback")
        with checked(
            box, args.source, args.sha256, "upgrade"
        ) as (folder, tarball, digest):
            release, facts = Release.at(folder), probe()
            host.check_upgrade(box, release, facts, Options())
            if release.version != version("hostbox"):
                home = unpack(box, release)
                given = ("--from", tarball, "--sha256", digest)
                fresh = (home / "bin/hostbox", "host", "upgrade", *given)
                return subprocess.call(fresh)
            existing = may_skip(box)
            done = host.upgrade(box, release, facts)
        tested(box, release.version, existing)
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    print(
        f"Upgraded to {release.version}.\n"
        f"Pool: {host.saved_pool_line(box, done.facts)}.\n{done.statement}"
    )
    return 0


def asked(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        return ""


def uninstall(_: None, args) -> int:
    box, name = target(), socket.gethostname()
    confirm = args.confirm
    arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, "ARCH")
    tarball = f"hostbox-{version('hostbox')}-linux-{arch}.tar.gz"  # before it goes
    if args.purge and confirm is None and sys.stdin.isatty():
        confirm = asked(f"This deletes every disk. Type {name} to go on: ")

    def stop_machines() -> None:
        from hostbox.lock import holder

        if holder(box.at(str(INSTALL.run / "hostboxd.pid"))) is None:
            return
        client = owner(box)
        left = moving(client) if answers(client) else []
        if left:
            raise Failed(f"still not stopped: {', '.join(left)}; nothing removed")

    try:
        as_root()
        sweep(box)
        kept = host.uninstall(box, stop_machines, name, args.purge, confirm)
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1
    print("hostbox is removed. Docker, Tailscale, and nftables stay.")
    if line := docker_ce.left(box):
        print(line)
    for path in kept:
        print(f"Kept {path}: {size_of(Path(path))} MiB.")
    if kept:
        print(f"To delete them and the disk pool: sudo sh install.sh --from {tarball} "
              "--purge")  # fmt: skip
    return 0


def size_of(path: Path) -> int:
    """What `du -sm` says: the blocks each file holds, a hard link once, in MiB
    rounded up, so a sparse disk counts what it holds and a small folder is not 0."""
    seen, found = set(), 0
    names = [str(path)]
    for top, folders, files in os.walk(path):
        names += [os.path.join(top, name) for name in (*folders, *files)]
    for name in names:
        with suppress(OSError):
            got = os.lstat(name)
            if (got.st_dev, got.st_ino) not in seen:
                seen.add((got.st_dev, got.st_ino))
                found += got.st_blocks * 512
    return -(-found // 2**20)


def resize_confirmed(box: Box, facts, yes: bool) -> Callable[[Pool, Pool], bool]:
    """What a resize, or a rerun that sizes the pool again, shows before it asks."""

    def confirmed(old: Pool, fresh: Pool) -> bool:
        limited = host.disks_limited(host.saved_config(box))
        print(
            f"Now: {pool_description(old, limited, fresh)}.\n"
            f"New: {pool_description(fresh, limited)}."
        )
        for note in host.resize_notes(facts, fresh, held(box)):
            print(note)
        return applying(yes)

    return confirmed


def applying(yes: bool = False) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        print(inert(f"hostbox: {NEEDS_YES}"), file=sys.stderr)
        return False
    return asked("Apply? [y/N] ").lower() == "y"


def resize(_: None, args) -> int:
    try:
        as_root()
        box, facts = target(), probe()
        confirmed = resize_confirmed(box, facts, args.yes)
        return 0 if host.resize(box, facts, confirmed) else 1
    except STOPPED as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return 1


def status(_: None, args) -> int:
    box = target()
    found = host.status(box)
    if found is None:
        print("hostbox is not installed here.", file=sys.stderr)
        return 1
    facts = probe()
    now = host.pool_memory(box, facts, lambda: held(box))
    found["poolMemory"] = asdict(now) if now else None
    short = f"Memory: {short_line(now)}.\n" if now and now.short_mib else ""
    left = host.unfinished_line(found["upgrading"])
    packages = debian.finding(box)
    said = (
        f"hostbox {found['version']}, install {found['installId']}, "
        f"runtime {found['runtime']}, "
        f"hostboxd {'running' if found['hostboxd'] else 'not running'}.\n"
        + (f"{found['why']}\n" if found["why"] else "")
        + (f"{left[0].upper()}{left[1:]}\n" if left else "")
        + (f"{copies[0].upper()}{copies[1:]}.\n" if (copies := work_left(box)) else "")
        + f"Pool: {host.saved_pool_line(box, facts)}.\n{short}"
        + (f"Debian packages: {packages.said}.\n" if packages else "")
        + found["isolation"]
    )
    show(args, found, said)
    return 0


def made_by(_: None, args) -> int:
    """The owner's word for a database that names no runtime and that no runtime
    finds a disk of: which one made its machines."""
    database = dirs().data / "hostbox.sqlite3"
    if not database.is_file():
        print(inert(f"hostbox: there is no database at {database}"), file=sys.stderr)
        return 1
    try:
        opened = store_at(database)
    except CannotStart as why:
        print(inert(f"hostbox: {why}"), file=sys.stderr)
        return why.code
    with closing(opened) as store:
        if store.meta.runtime not in (None, args.runtime):
            said = f"the database already records that {store.meta.runtime} made"
            print(inert(f"hostbox: {said} its machines"), file=sys.stderr)
            return REFUSED
        store.record_runtime(args.runtime)
    print(
        f"Recorded that {args.runtime} made the machines in {database}. Start "
        f"hostboxd on {args.runtime}: a machine whose disk it does not list shows "
        "disk_missing, and comes back stopped if the disk does."
    )
    return 0
