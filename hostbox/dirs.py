"""Resolve config, data and run directories for local and system installs."""

import os
from pathlib import Path
from typing import NamedTuple

NAMES = ("HOSTBOX_CONFIG_DIR", "HOSTBOX_DATA_DIR", "HOSTBOX_RUN_DIR")


class Dirs(NamedTuple):
    config: Path
    data: Path
    run: Path

    def binding(self, pid: int, address: str) -> str:
        """Bind the daemon's final PID and listener to its actual config directory."""
        config = self.config.stat()
        return f"{config.st_dev} {config.st_ino} {pid} {address}"

    def publish(self, address: str) -> None:
        (self.run / "hostboxd.identity").write_text(self.binding(os.getpid(), address))
        (self.run / "hostboxd.url").write_text(address)


INSTALL = Dirs(Path("/etc/hostbox"), Path("/var/lib/hostbox"), Path("/run/hostbox"))


def dirs() -> Dirs:
    home = Path.home() / ".hostbox"
    found = tuple(INSTALL) if INSTALL.config.is_dir() else (home, home, home)
    pairs = zip(NAMES, found, strict=True)
    return Dirs(*(Path(os.environ.get(name, path)) for name, path in pairs))
