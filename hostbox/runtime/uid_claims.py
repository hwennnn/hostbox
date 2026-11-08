import os
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

from hostbox.runtime.base import RuntimeUnavailable

CLAIMS = Path("/run/hostbox/uids")
UID_FLOOR, UID_COUNT, UID_STRIDE, RANGE_SIZE = 200_000, 10_000_000, 1000, 3
UID_END = UID_FLOOR + UID_COUNT


def disk_ranges() -> Iterator[int]:
    return iter(range(UID_FLOOR + UID_STRIDE, UID_END, UID_STRIDE))


def microvm_uids() -> Iterator[int]:
    """A claim names only the first uid of a range, so these stay out of every range."""
    uids = range(UID_FLOOR, UID_END)
    return (uid for uid in uids if uid % UID_STRIDE >= RANGE_SIZE)


def claim(uid: int, owner: str) -> bool:
    """True when the uid is this owner's. A host with no /run/hostbox cannot say."""
    if not CLAIMS.parent.is_dir():
        return True
    try:
        CLAIMS.mkdir(exist_ok=True)
        with suppress(FileExistsError):
            os.symlink(owner, CLAIMS / str(uid))
            return True
        return False
    except OSError as error:
        raise RuntimeUnavailable(f"cannot claim uid {uid}: {error!r}") from error


def release(uid: int) -> None:
    (CLAIMS / str(uid)).unlink(missing_ok=True)
