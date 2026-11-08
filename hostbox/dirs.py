import os
from dataclasses import astuple, dataclass
from pathlib import Path

NAMES = ("HOSTBOX_CONFIG_DIR", "HOSTBOX_DATA_DIR", "HOSTBOX_RUN_DIR")


@dataclass(frozen=True)
class Dirs:
    config: Path
    data: Path
    run: Path


INSTALL = Dirs(Path("/etc/hostbox"), Path("/var/lib/hostbox"), Path("/run/hostbox"))


def dirs() -> Dirs:
    home = Path.home() / ".hostbox"
    found = astuple(INSTALL) if INSTALL.config.is_dir() else (home, home, home)
    pairs = zip(NAMES, found, strict=True)
    return Dirs(*(Path(os.environ.get(name, path)) for name, path in pairs))
