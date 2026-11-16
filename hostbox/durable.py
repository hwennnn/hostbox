"""Files that must be whole after a power loss: hostbox's records and keys."""

import ctypes
import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from tempfile import mkstemp
from typing import IO, Any

LIBC = ctypes.CDLL(None, use_errno=True)


def sync(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def syncfs(path: Path) -> None:
    """Everything written to the filesystem that holds `path` reaches the disk: one
    call, where a sync of each file of a release takes one journal commit each. A
    Mac has no syncfs, and runs no host install, so there it syncs `path` alone."""
    if not hasattr(LIBC, "syncfs"):
        return sync(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        if LIBC.syncfs(descriptor):
            raise OSError(ctypes.get_errno(), f"syncfs {path} failed")
    finally:
        os.close(descriptor)


def write(path: Path, data: bytes, mode: int = 0o600) -> None:
    """The bytes reach the disk before the name does, and the name before this
    returns, so a power loss leaves the old file or the new one, never a part.
    Each writer has a temporary file of its own, so two cannot publish a mix."""
    publish(path, lambda file: file.write(data), mode)


def publish(path: Path, fill: Callable[[IO[bytes]], object], mode: int = 0o600) -> None:
    descriptor, name = mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(descriptor, "wb") as file:
            os.fchmod(file.fileno(), mode)
            fill(file)
            file.flush()
            os.fsync(file.fileno())
        os.rename(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    sync(path.parent)


def unreadable(path: Path, why: object) -> None:
    """A file a power loss left empty or cut short holds nothing, so it goes."""
    logging.warning("%s cannot be read (%s): removed and treated as missing", path, why)
    path.unlink(missing_ok=True)


def read_json(path: Path) -> dict[str, Any] | None:
    """The object the file holds, or None when it is missing or cannot be read."""
    try:
        found = json.loads(path.read_bytes())
        if isinstance(found, dict):
            return found
        why: object = f"a {type(found).__name__}, not an object"
    except FileNotFoundError:
        return None
    except ValueError as error:
        why = error
    unreadable(path, why)
    return None
