"""Whether a microVM's guest memory is on the host's 2 MiB pages."""

import re
from pathlib import Path

THP = Path("/sys/kernel/mm/transparent_hugepage/enabled")
MAPPING = re.compile(r"([0-9a-f]+)-([0-9a-f]+) (\S+)")


def asked(mem_mib: int) -> dict[str, str]:
    """Firecracker's madvise of the guest's memory alone, where the kernel has
    transparent huge pages and the size is whole 2 MiB pages, which it requires."""
    return {"huge_pages": "Transparent"} if mem_mib % 2 == 0 and THP.exists() else {}


def setting() -> str | None:
    """The host's mode, `always`, `madvise`, or `never`, or None without one."""
    try:
        found = re.search(r"\[(\w+)\]", THP.read_text())
    except OSError:
        return None
    return found[1] if found else None


def guest_backing(smaps: str, mem_mib: int) -> tuple[int, int]:
    """Bytes on huge pages and resident, of the VMM's largest readable mappings
    that together make up the guest's memory."""
    maps: list[list[int]] = []
    for line in smaps.splitlines():
        if head := MAPPING.match(line):
            size = int(head[2], 16) - int(head[1], 16)
            maps.append([size if head[3].startswith("r") else 0, 0, 0])
        elif maps and line.startswith(("Rss:", "AnonHugePages:")):
            maps[-1][1 if line.startswith("A") else 2] = int(line.split()[1]) * 1024
    huge = rss = 0
    left = mem_mib * 2**20
    for size, anon_huge, resident in sorted(maps, reverse=True):
        if left <= 0 or not size:
            break
        left, huge, rss = left - size, huge + anon_huge, rss + resident
    return huge, rss
