"""Files that must be whole after a power loss: hostbox's records and keys."""

import ctypes
import fcntl
import json
import logging
import os
import struct
from collections.abc import Callable
from pathlib import Path
from tempfile import mkstemp
from typing import IO, Any

LIBC = ctypes.CDLL(None, use_errno=True)
GETFLAGS, SETFLAGS, NOATIME = 0x80086601, 0x40086602, 0x80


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


def no_atime(descriptor: int) -> None:
    """A read of the file no longer notes when it happened. On a `relatime` mount
    the first read after each change does, and on ext4 that waits for the journal,
    which a busy disk can hold for a second. Where the filesystem has no such
    flag, reads note it as the mount says."""
    try:
        found = struct.unpack("i", fcntl.ioctl(descriptor, GETFLAGS, bytes(4)))[0]
        if not found & NOATIME:
            fcntl.ioctl(descriptor, SETFLAGS, struct.pack("i", found | NOATIME))
    except OSError:
        pass


def no_atime_held(path: Path) -> None:
    """Through a descriptor this process already holds on the file: closing one of
    its own would drop every POSIX lock the process holds on it, SQLite's too."""
    wanted = os.path.realpath(path)
    try:
        held = os.listdir("/proc/self/fd")
    except OSError:
        return
    for name in held:
        try:
            if os.readlink(f"/proc/self/fd/{name}") == wanted:
                return no_atime(int(name))
        except OSError:
            continue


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
            no_atime(file.fileno())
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
