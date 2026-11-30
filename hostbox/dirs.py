import os
from pathlib import Path
from typing import NamedTuple

NAMES = ("HOSTBOX_CONFIG_DIR", "HOSTBOX_DATA_DIR", "HOSTBOX_RUN_DIR")


class Dirs(NamedTuple):
    config: Path
    data: Path
    run: Path


INSTALL = Dirs(Path("/etc/hostbox"), Path("/var/lib/hostbox"), Path("/run/hostbox"))


def dirs() -> Dirs:
    home = Path.home() / ".hostbox"
    found = tuple(INSTALL) if INSTALL.config.is_dir() else (home, home, home)
    pairs = zip(NAMES, found, strict=True)
    return Dirs(*(Path(os.environ.get(name, path)) for name, path in pairs))
