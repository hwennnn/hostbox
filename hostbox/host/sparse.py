"""Estimate how much more space a sparse guest disk can consume on macOS."""

import shutil
from collections.abc import Callable
from pathlib import Path

GIB = 2**30
DISKS = ("disk", "diffdisk")


def vm_disk_line(
    home: Path | None = None,
    free: Callable[[Path], int] = lambda path: shutil.disk_usage(path).free,
) -> str | None:
    """Its disk is sparse: the Mac gives it blocks only as the guest writes them."""
    folder = (home or Path.home()) / ".lima/hostbox"
    found = [folder / name for name in DISKS if (folder / name).is_file()]
    if not found:
        return None
    stat = found[0].stat()
    held, size = -(-stat.st_blocks * 512 // GIB), stat.st_size // GIB
    more, left = max(size - held, 0), free(folder) // GIB
    said = (
        f"hostbox's virtual machine holds {held} GiB of this Mac's disk, and as "
        f"machines fill its pool it can come to hold {size} GiB, {more} GiB more. "
        f"This Mac has {left} GiB free."
    )
    if more > left:
        said += (
            f" Free {more - left} GiB more on this Mac before its machines fill their "
            "disks: once the Mac's disk is full, the virtual machine cannot write."
        )
    return said
