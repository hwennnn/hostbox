import os
import socket
import subprocess
import sys
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from hostbox.cli import expose
from hostbox.cli.commands import show
from hostbox.cli.service import POLL_SECONDS, answers, moving
from hostbox.client.client import Client, HostboxError
from hostbox.host import install as host
from hostbox.host.box import Box, Failed, read, strict
from hostbox.host.checks import Report, Verdict, report
from hostbox.host.install import TOKEN, Options
from hostbox.host.own import HOST_SIGNERS
from hostbox.host.plan import Pool, Refused, pool_line
from hostbox.host.probe import PORT, probe
from hostbox.host.release import Release, unpack
from hostbox.host.signed import kept, verify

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
        print(f"hostbox: {why}; the connect line uses SSH", file=sys.stderr)


def target() -> Box:
    return Box(ready=wait_for_hostboxd, expose=exposed)


def owner(box: Box) -> Client:
    return Client(URL, read(box, TOKEN))


def self_test(client: Client) -> None:
    machine = client.settle(client.create({"templateId": "base"}))
    try:
        answer = client.exec(machine["id"], SELF_TEST)
    finally:
        client.settle(client.delete(machine["id"], confirm=machine["id"]))
    if answer.get("exitCode") != 0:
        raise Failed(f"the self-test failed: {answer}")
    print(f"Self-test passed: a new machine ran {SELF_TEST['cmd']}, and is deleted.")


@contextmanager
def opened(source: Path) -> Iterator[Path]:
    with TemporaryDirectory() as folder, tarfile.open(source) as tarball:
        tarball.extractall(folder, filter="data")
        yield next(Path(folder).glob("**/manifest.json")).parent


@contextmanager
def checked(
    box: Box, source: Path, given: str | None
) -> Iterator[tuple[Path, Path, str]]:
    with TemporaryDirectory() as private:
        tarball = kept(source, Path(private))
        digest = verify(tarball, given, host=box.at(HOST_SIGNERS))
        with opened(tarball) as folder:
            yield folder, tarball, digest


def address() -> str:
    try:
        return strict(("hostname", "-I")).split()[0]
    except (Failed, IndexError):
        return socket.gethostname()


def noted(found: Report) -> None:
    for finding in found.findings:
        if finding.verdict in (Verdict.NOTE, Verdict.WARN):
            print(f"{finding.check}: {finding.said}")


def install(_: None, args) -> int:
    box, facts = target(), probe()
    options = Options(
        force=args.force, adopt=args.adopt, resize=args.resize,
        expose=args.expose, require_vm=args.require_vm, runtime=args.runtime,
    )  # fmt: skip
    try:
        with checked(box, args.source, args.sha256) as (folder, _, _):
            done = host.install(box, Release.at(folder), facts, options)
        if done.changed:
            self_test(owner(box))
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    noted(report(done.facts))
    print(done.statement)
    user = os.environ.get("SUDO_USER", "root")

    def pair() -> str:
        return owner(box).make_pair_code()["code"]

    print(host.connect_lines(done.url, user, address(), sys.stdout.isatty(), pair))
    return 0


def upgrade(_: None, args) -> int:
    box = target()
    try:
        as_root()
        if args.rollback:
            print(f"Back on {host.rollback(box)}.")
            return 0
        if args.source is None:
            raise Refused("say which release: --from RELEASE, or --rollback")
        with checked(box, args.source, args.sha256) as (folder, tarball, digest):
            release, facts = Release.at(folder), probe()
            host.check_upgrade(box, release, facts, Options())
            if release.version != version("hostbox"):
                home = unpack(box, release)
                given = ("--from", tarball, "--sha256", digest)
                fresh = (home / "bin/hostbox", "host", "upgrade", *given)
                return subprocess.call(fresh)
            done = host.upgrade(box, release, facts)
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    print(f"Upgraded to {release.version}.\n{done.statement}")
    return 0


def asked(question: str) -> str:
    try:
        return input(question).strip()
    except EOFError:
        return ""


def uninstall(_: None, args) -> int:
    box, name = target(), socket.gethostname()
    confirm = args.confirm
    if args.purge and confirm is None and sys.stdin.isatty():
        confirm = asked(f"This deletes every disk. Type {name} to go on: ")

    def stop_machines() -> None:
        client = owner(box)
        left = moving(client) if answers(client) else []
        if left:
            raise Failed(f"still not stopped: {', '.join(left)}; nothing removed")

    try:
        as_root()
        kept = host.uninstall(box, stop_machines, name, args.purge, confirm)
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    print("hostbox is removed. Docker, Tailscale, and nftables stay.")
    print("The dirty limits stay in force until the next boot.")
    for path in kept:
        print(f"Kept {path}: {size_of(Path(path)) // 2**20} MiB.")
    return 0


def size_of(folder: Path) -> int:
    files = (path for path in folder.rglob("*") if path.is_file())
    return sum(path.stat().st_size for path in files)


def resize(_: None, args) -> int:
    def confirmed(old: Pool, fresh: Pool) -> bool:
        print(f"Now: {pool_line(old)}.\nNew: {pool_line(fresh)}.")
        if args.yes:
            return True
        if not sys.stdin.isatty():
            print("hostbox: off a terminal this needs --yes", file=sys.stderr)
            return False
        return asked("Apply? [y/N] ").lower() == "y"

    try:
        as_root()
        return 0 if host.resize(target(), probe(), confirmed) else 1
    except STOPPED as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1


def status(_: None, args) -> int:
    box = target()
    found = host.status(box)
    if found is None:
        print("hostbox is not installed here.", file=sys.stderr)
        return 1
    said = (
        f"hostbox {found['version']}, install {found['installId']}, "
        f"runtime {found['runtime']}, "
        f"hostboxd {'running' if found['hostboxd'] else 'not running'}.\n"
        f"Pool: {host.saved_pool_line(box)}.\n{found['isolation']}"
    )
    show(args, found, said)
    return 0
