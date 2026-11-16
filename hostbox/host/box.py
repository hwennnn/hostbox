import grp
import os
import stat
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePath

from hostbox import durable

NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW


class Failed(Exception):
    pass


def strict(argv: Sequence[str]) -> str:
    try:
        done = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True
        )
    except OSError as why:
        raise Failed(f"{argv[0]}: {why}") from why
    if done.returncode:
        said = (done.stderr or done.stdout).strip()
        raise Failed(f"{' '.join(map(str, argv))} failed: {said}")
    return done.stdout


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
    return group and stat.S_IMODE(found.st_mode) == mode and target.read_text() == text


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
