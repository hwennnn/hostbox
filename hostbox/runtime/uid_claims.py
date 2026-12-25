"""Reserve host UID ranges for guest isolation."""

import os
from collections.abc import Iterator, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from hostbox.runtime.base import HostRefused, RuntimeUnavailable

CLAIMS = Path("/run/hostbox/uids")
STRIDE, RANGE_SIZE = 1000, 3


@dataclass(frozen=True)
class UidBlock:
    """An install's guests' host uids, fixed for its life, so no disk moves block."""

    first: int
    count: int

    last = property(lambda self: self.first + self.count - 1)

    def disk_ranges(self) -> Iterator[int]:
        return iter(range(self.first + STRIDE, self.last + 1, STRIDE))

    def microvm_uids(self) -> Iterator[int]:
        """A claim names only the first uid of a range, so these stay out of all."""
        uids = range(self.first, self.last + 1)
        return (uid for uid in uids if (uid - self.first) % STRIDE >= RANGE_SIZE)

    def project(self, uid: int) -> int:
        return (uid - self.first) // STRIDE


def configured(config: Mapping) -> UidBlock:
    """The block an install's config records, or with none the default."""
    first = config.get("guests", {}).get("first_uid", 200_000)
    return UidBlock(int(first), 10_000_000)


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
    except PermissionError as error:
        raise HostRefused(
            f"cannot claim uid {uid}: uid {os.geteuid()} cannot write {CLAIMS}, and "
            "these claims are shared across the host. Leave them in place and "
            "ask the host administrator to check the installed service and permissions"
        ) from error
    except OSError as error:
        raise RuntimeUnavailable(f"cannot claim uid {uid}: {error!r}") from error


def release(uid: int) -> None:
    (CLAIMS / str(uid)).unlink(missing_ok=True)
