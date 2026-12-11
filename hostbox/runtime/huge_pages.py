"""Whether a microVM's guest memory is on the host's 2 MiB pages."""

import errno
import logging
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

THP = Path("/sys/kernel/mm/transparent_hugepage/enabled")
PMD = Path("/sys/kernel/mm/transparent_hugepage/hpage_pmd_size")
BUDDY, MEMINFO = Path("/proc/buddyinfo"), Path("/proc/meminfo")
RECLAIM = Path("/sys/fs/cgroup/memory.reclaim")
OFF, PAGE = "HOSTBOX_HUGE_PAGE_RECLAIM", os.sysconf("SC_PAGE_SIZE")
_room = threading.Lock()
# A round that frees less than a quarter of what it asked gained too little. Its
# gain in whole blocks would not do: a second round past slab adds few, yet the
# guest's faults compact the memory it freed into the blocks they need.
GAIN, WINDOW, FIRST_PAUSE, LONGEST_PAUSE = 4, 600.0, 60.0, 3600.0
clock = time.monotonic


@dataclass
class Held:
    """What `hostboxd` has asked of the kernel, across all machines."""

    until: float = 0.0
    pause: float = 0.0
    asked: deque[tuple[float, int]] = field(default_factory=deque)
    no_swappiness: bool = False
    no_reclaim: bool = False


_held = Held()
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


def free_in_blocks(buddyinfo: str, order: int, page: int) -> int:
    """Bytes free in blocks of 2**order pages or larger, over every zone."""
    blocks = 0
    for line in buddyinfo.splitlines():
        counts = line.split()[4:]
        blocks += sum(int(n) << i for i, n in enumerate(counts) if i >= order)
    return blocks * page


def memory(meminfo: str) -> dict[str, int]:
    lines = (line.partition(":") for line in meminfo.splitlines())
    return {key: int(value.split()[0]) * 1024 for key, _, value in lines}


def wanted(mem_mib: int, buddyinfo: str, meminfo: str, order: int, page: int) -> int:
    """Bytes the guest's memory lacks in free huge-page blocks, but no more than the
    kernel counts reclaimable without swapping."""
    info = memory(meminfo)
    short = mem_mib * 2**20 - free_in_blocks(buddyinfo, order, page)
    return max(0, min(short, info["MemAvailable"] - info["MemFree"]))


def make_room(mem_mib: int) -> int:
    """Before a boot that asks for huge pages, has the kernel reclaim at once what the
    guest lacks, so its faults find free memory to compact into whole blocks. Where
    slab sits between the freed pages, the blocks are still short, and a second round
    reclaims what they lack, the last. A boot that finds another reclaiming boots on
    what the host has. Returns the MiB asked, and 0 on any refusal."""
    if os.environ.get(OFF) == "0" or setting() not in ("always", "madvise"):
        return 0
    if not RECLAIM.exists():
        if not _held.no_reclaim:
            _held.no_reclaim = True
            logging.warning("no room made for huge pages: the kernel has no "
                            "memory.reclaim (Linux 5.19)")  # fmt: skip
        return 0
    if not _room.acquire(blocking=False):
        logging.info("another boot is making room for huge pages: not waiting")
        return 0
    try:
        return _rounds(mem_mib)
    except (OSError, ValueError, KeyError) as why:
        logging.info("no room made for huge pages: %r", why)
        return 0
    finally:
        _room.release()


def _rounds(mem_mib: int) -> int:
    """Each round within the budget: no round while a back-off holds, which doubles
    on each round that gained too little, and no more than the host's memory asked in
    any 10 minutes. With swap, a round takes the page cache alone, or nothing."""
    order = (int(PMD.read_text()) // PAGE).bit_length() - 1
    began, asked, gained = clock(), 0, 0
    for _ in range(2):
        now = clock()  # A round counts from when it ended, however slow.
        while _held.asked and _held.asked[0][0] <= now - WINDOW:
            _held.asked.popleft()
        buddy, info = BUDDY.read_text(), MEMINFO.read_text()
        if not (mib := wanted(mem_mib, buddy, info, order, PAGE) >> 20):
            break
        left = (memory(info)["MemTotal"] >> 20) - sum(n for _, n in _held.asked)
        if now < _held.until or left <= 0:
            why = "a back-off" if now < _held.until else "the 10-minute budget"
            logging.info("no room made for huge pages: %s holds it", why)
            break
        swap = memory(info).get("SwapTotal", 0) > 0
        if swap and _held.no_swappiness:
            break
        mib, before = min(mib, left), memory(info)["MemFree"]
        try:
            RECLAIM.write_text(f"{mib}M swappiness=0" if swap else f"{mib}M")
        except BlockingIOError:
            pass  # The kernel reclaimed less than asked.
        except OSError as why:
            if why.errno != errno.EINVAL or not swap:
                raise
            _held.no_swappiness = True
            said = "the kernel takes no swappiness= in memory.reclaim (Linux 6.11)"
            logging.warning("no room made for huge pages with swap on: %s", said)
            break
        _held.asked.append((clock(), mib))
        asked, got = asked + mib, memory(MEMINFO.read_text())["MemFree"]
        gained += got - before
        if (got - before) * GAIN < mib << 20:
            _held.pause = min(LONGEST_PAUSE, 2 * _held.pause or FIRST_PAUSE)
            _held.until = clock() + _held.pause
            logging.info("huge-page reclaim gained too little: none for %d s",
                         _held.pause)  # fmt: skip
            break
        _held.pause = 0.0
    if asked:
        took, blocks = clock() - began, free_in_blocks(BUDDY.read_text(), order, PAGE)
        logging.info("reclaimed %d MiB for huge pages in %.2f s: %d MiB more free, "
                     "%d MiB in free 2 MiB blocks", asked, took, gained >> 20,
                     blocks >> 20)  # fmt: skip
    return asked
