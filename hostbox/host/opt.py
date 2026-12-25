"""~/.hostbox/opt: a folder per client version, and Lima if hostbox fetched it."""

import os
import re
import shutil
from collections.abc import Callable, Sequence
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

VERSION = "2.2.1"
ARCHIVE = f"lima-{VERSION}-Darwin-arm64.tar.gz"
SHA256 = "9e9eacce88f37e185c346bad73aa6136f738d8cdf8c3bb23cd42b071824bc66e"
URL = f"https://github.com/lima-vm/lima/releases/download/v{VERSION}/{ARCHIVE}"
CLIENT = re.compile(r"\d+\.\d+\.\d+\S*")


def folder() -> Path:
    return Path.home() / ".hostbox/opt"


def on_path() -> None:
    """The Lima hostbox fetched goes first, so an older limactl on PATH is passed."""
    bin = folder() / "lima/bin"
    if (bin / "limactl").is_file():
        os.environ["PATH"] = f"{bin}{os.pathsep}{os.environ.get('PATH', '')}"


def fetch(run: Callable[[Sequence[str]], str], sha256: str = SHA256) -> None:
    import hashlib  # Every command on a Mac imports this module.

    lima = folder() / "lima"
    lima.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=lima.parent, prefix=".lima.") as work:
        archive = Path(work) / ARCHIVE
        run(("curl", "-fsSL", "--retry", "3", "-o", str(archive), URL))
        with archive.open("rb") as file:
            got = hashlib.file_digest(file, "sha256").hexdigest()
        if got != sha256:
            from hostbox.host.box import Failed  # The CLI imports this on every run.

            raise Failed(f"{URL} is {got}, not the {sha256} this release pins")
        (unpacked := Path(work) / "lima").mkdir()
        run(("tar", "-xzf", str(archive), "-C", str(unpacked)))
        shutil.rmtree(lima, ignore_errors=True)
        unpacked.rename(lima)
    on_path()


def installed() -> list[Path]:
    found = folder().iterdir() if folder().is_dir() else ()
    return [p for p in found if p.name == "lima" or CLIENT.fullmatch(p.name)]


def remove() -> None:
    """The client's versions, Lima if hostbox fetched it, and the link into them."""
    link = Path.home() / ".local/bin/hostbox"
    gone = installed()
    with suppress(OSError):
        if set(gone) & {to := Path(os.readlink(link)), *to.parents}:
            link.unlink()
    for path in gone:
        shutil.rmtree(path)
    for empty in (link.parent, link.parent.parent, folder(), folder().parent):
        with suppress(OSError):
            empty.rmdir()
