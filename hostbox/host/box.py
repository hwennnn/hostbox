"""Run host commands and install files through a testable system interface."""

import grp
import os
import stat
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from threading import Thread

from hostbox import durable
from hostbox.host.steps import Steps

NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
SOCKET = "/var/run/docker.sock"  # hostboxd's engine: its unit sets no DOCKER_HOST
# Each picks an engine, or how to reach one, over DOCKER_HOST.
CHOSEN_ELSEWHERE = (
    "DOCKER_CONTEXT",
    "DOCKER_TLS",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)


class Failed(Exception):
    def __init__(self, why: str = "", out: str = "") -> None:
        super().__init__(why)
        self.out = out  # what the command wrote on stdout before it failed


def environment(argv: Sequence[str]) -> dict[str, str] | None:
    """For `docker`, one that reaches hostboxd's engine whatever the caller's
    variables and Docker config pick, since DOCKER_HOST beats a config's current
    context; for `apt-get`, the caller's in the C locale, so a lock it waits on reads
    as apt's own English words; for anything else, None, so the caller's."""
    if argv and PurePath(argv[0]).name == "apt-get":
        return dict(os.environ, LC_ALL="C")
    if not argv or PurePath(argv[0]).name != "docker":
        return None
    kept = {k: v for k, v in os.environ.items() if k not in CHOSEN_ELSEWHERE}
    return kept | {"DOCKER_HOST": f"unix://{SOCKET}"}


def strict(
    argv: Sequence[str], heard: Callable[[str], None] | None = None, *, timeout=None
) -> str:
    """Its stdout. With `heard`, each line on its stderr goes there as it comes."""
    if heard:
        return streamed(argv, heard)
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env=environment(argv), timeout=timeout,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as why:
        raise Failed(f"{argv[0]}: {why}") from why
    if done.returncode:
        said = (done.stderr or done.stdout).strip()
        raise Failed(f"{' '.join(map(str, argv))} failed: {said}")
    return done.stdout


def streamed(argv: Sequence[str], heard: Callable[[str], None]) -> str:
    pipe, out = subprocess.PIPE, []
    try:
        child = subprocess.Popen(
            argv, stdin=subprocess.DEVNULL, stdout=pipe, stderr=pipe, text=True,
            env=environment(argv),
        )  # fmt: skip
    except OSError as why:
        raise Failed(f"{argv[0]}: {why}") from why
    with child:
        reader = Thread(target=lambda: out.append(child.stdout.read()))
        reader.start()
        last = ""
        for line in child.stderr:
            heard(line := line.rstrip("\n"))
            last = line.strip() or last
        reader.join()
    if child.returncode:
        # Every line reached the person already; the last says why.
        said = last or out[0].strip()
        raise Failed(f"{' '.join(map(str, argv))} failed: {said}", out[0])
    return out[0]


def gid_of(group: str) -> int:
    try:
        return grp.getgrnam(group).gr_gid
    except KeyError as why:
        raise Failed(f"this host has no group {group}") from why


@dataclass(frozen=True)
class Box:
    ready: Callable[[], None]
    root: Path = Path("/")
    run: Callable[[Sequence[str]], str] = strict
    expose: Callable[[Path], None] | None = None
    gid: Callable[[str], int] = gid_of
    steps: Steps = field(default_factory=Steps, compare=False)

    def at(self, path: str) -> Path:
        return self.root / path.lstrip("/")

    def asks(self, *argv: str) -> bool:
        try:
            self.run(argv)
        except Failed:
            return False
        return True


def same(target: Path, text: str, mode: int, gid: int) -> bool:
    found = target.stat()
    group = gid < 0 or found.st_gid == gid
    # Bytes, since a file a power loss tore need not be text.
    mode_fits = stat.S_IMODE(found.st_mode) == mode
    return group and mode_fits and target.read_bytes() == text.encode()


def fits(target: Path, text: str, mode: int = 0o644, gid: int = -1) -> bool:
    return target.exists() and same(target, text, mode, gid)


def temporary[P: PurePath](target: P) -> P:
    return target.with_name(f".{target.name}.new")


def put(
    box: Box, path: str, text: str, mode: int = 0o644, group: str | None = None
) -> bool:
    target = box.at(path)
    fresh = temporary(target)
    if fresh.is_file() and not fresh.is_symlink():
        fresh.unlink()
    gid = -1 if group is None else box.gid(group)
    if fits(target, text, mode, gid):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    with os.fdopen(os.open(fresh, NEW_FILE, 0o600), "w") as file:
        os.chown(file.fileno(), os.geteuid(), gid)
        os.chmod(file.fileno(), mode)
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    fresh.replace(target)
    durable.sync(target.parent)
    return True


def read(box: Box, path: str) -> str:
    target = box.at(path)
    return target.read_text() if target.exists() else ""
