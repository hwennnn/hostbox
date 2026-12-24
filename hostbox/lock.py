"""Coordinate daemon ownership through an advisory file lock."""

import fcntl
import os
import stat
from pathlib import Path


def claim(fd: int) -> None:
    os.ftruncate(fd, 0)
    os.pwrite(fd, str(os.getpid()).encode(), 0)


def hold(path: Path) -> int | None:
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    claim(fd)
    return fd


def holder(path: Path) -> int | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("invalid daemon lock")
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        value = os.read(fd, 16)
        if len(value) > 10 or not value.isdigit() or not 0 < int(value) < 2**31:
            raise OSError("invalid daemon PID") from None
        return int(value)
    finally:
        os.close(fd)
    return None
