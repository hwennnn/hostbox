import asyncio
import errno
import logging
from dataclasses import replace

import pytest

from hostbox.runtime import firecracker as fc
from hostbox.runtime import huge_pages
from tests.runtime.test_firecracker_jail import RESTORE, given  # noqa: F401


def zones(*counts: str) -> str:
    """/proc/buddyinfo with a DMA and a Normal zone: free blocks by order from 0."""
    named = zip(("DMA", "Normal"), counts, strict=True)
    return "".join(f"Node 0, zone {zone:>8} {free}\n" for zone, free in named)


# The host after a large file was read: no free block of 2 MiB, 4 KiB pages.
FULL = zones("10 8 11 9 6 7 2 5 3 0 0 0", "140 111 1368 666 13 4 6 5 3 0 0 0")
# 300 free blocks of 2 MiB and 100 of 4 MiB in Normal, 1 of 8 MiB in DMA.
ROOMY = zones("0 0 0 0 0 0 0 0 0 0 0 1", "5 5 5 5 5 5 5 5 5 300 100")
MEMINFO = """\
MemTotal:        8112496 kB
MemFree:          111616 kB
MemAvailable:    7596032 kB
Cached:          5770240 kB
SwapTotal:             0 kB
"""
SWAP = MEMINFO.replace("SwapTotal:             0", "SwapTotal:       4194300")
PAGE, ORDER = 4096, 9


@pytest.fixture
def host(tmp_path, monkeypatch):
    """Stand-ins for the files the kernel gives, and the reclaim file, whose writes
    are recorded one a line."""
    files = {"BUDDY": FULL, "MEMINFO": MEMINFO, "PMD": "2097152\n",
             "THP": "always [madvise] never\n"}  # fmt: skip
    for name, text in files.items():
        (tmp_path / name).write_text(text)
        monkeypatch.setattr(huge_pages, name, tmp_path / name)
    reclaim = tmp_path / "memory.reclaim"
    reclaim.touch()

    class Reclaim(type(reclaim)):
        def write_text(self, text):
            with open(self, "a") as file:
                file.write(text + "\n")

    monkeypatch.setattr(huge_pages, "RECLAIM", Reclaim(reclaim))
    monkeypatch.setattr(huge_pages, "PAGE", PAGE)
    monkeypatch.delenv(huge_pages.OFF, raising=False)
    monkeypatch.setattr(huge_pages, "_held", huge_pages.Held())
    monkeypatch.setattr(huge_pages, "clock", lambda: host_clock[0])
    host_clock[0] = 1000.0
    return tmp_path


host_clock = [0.0]


def frees(host, monkeypatch, *blocks):
    """Each write to the reclaim file frees what it asks and leaves the next count
    of free 2 MiB blocks, and the last count after that."""
    write, left = type(huge_pages.RECLAIM).write_text, list(blocks)

    def freed(self, text):
        write(self, text)
        free = left.pop(0) if len(left) > 1 else left[0]
        (host / "BUDDY").write_text(zones("0", f"0 0 0 0 0 0 0 0 0 {free}"))
        info = huge_pages.memory((host / "MEMINFO").read_text())
        more = info["MemFree"] // 1024 + (int(text.split("M")[0]) << 10)
        info_text = (host / "MEMINFO").read_text().splitlines()
        info_text[1] = f"MemFree: {more} kB"
        (host / "MEMINFO").write_text("\n".join(info_text) + "\n")

    monkeypatch.setattr(type(huge_pages.RECLAIM), "write_text", freed)


def written(host):
    return (host / "memory.reclaim").read_text().splitlines()


def test_free_memory_counts_only_blocks_of_2_mib_or_more():
    assert huge_pages.free_in_blocks(FULL, ORDER, PAGE) == 0
    assert huge_pages.free_in_blocks(ROOMY, ORDER, PAGE) == 1008 << 20


def test_a_guest_that_fits_in_the_free_blocks_reclaims_nothing():
    assert huge_pages.wanted(1000, ROOMY, MEMINFO, ORDER, PAGE) == 0


def test_a_guest_reclaims_what_its_memory_lacks_in_blocks():
    assert huge_pages.wanted(2048, FULL, MEMINFO, ORDER, PAGE) == 2048 << 20
    assert huge_pages.wanted(2048, ROOMY, MEMINFO, ORDER, PAGE) == 1040 << 20


def test_it_never_asks_for_more_than_the_kernel_counts_reclaimable():
    tight = MEMINFO.replace("7596032", "1111616")
    assert huge_pages.wanted(2048, FULL, tight, ORDER, PAGE) == 1_000_000 * 1024


def test_a_reclaim_that_freed_whole_blocks_is_not_repeated(host, monkeypatch):
    frees(host, monkeypatch, 1024)  # The cache was one long run: whole blocks.
    assert huge_pages.make_room(2048) == 2048
    assert written(host) == ["2048M"]


def test_a_second_round_reclaims_what_slab_left_short_and_no_more(host, monkeypatch):
    # Slab between the pages: 600 MiB whole, then 50 MiB more, which the guest's
    # faults still compact into blocks from the free memory.
    frees(host, monkeypatch, 300, 325)
    assert huge_pages.make_room(2048) == 2048 + 1448
    assert written(host) == ["2048M", "1448M"]
    (host / "BUDDY").write_text(FULL)
    (host / "MEMINFO").write_text(MEMINFO)
    assert huge_pages.make_room(2048) > 0  # Both rounds gained: no back-off.


def test_with_swap_a_reclaim_takes_no_anonymous_memory(host, monkeypatch):
    (host / "MEMINFO").write_text(SWAP)
    frees(host, monkeypatch, 1024)
    assert huge_pages.make_room(2048) == 2048
    assert written(host) == ["2048M swappiness=0"]


def test_with_swap_a_kernel_without_swappiness_reclaims_nothing(
    host, monkeypatch, caplog
):
    (host / "MEMINFO").write_text(SWAP)
    tried = []

    def refused(self, text):
        tried.append(text)
        raise OSError(errno.EINVAL, "Invalid argument")

    monkeypatch.setattr(type(huge_pages.RECLAIM), "write_text", refused)
    with caplog.at_level(logging.INFO):
        assert [huge_pages.make_room(2048) for _ in range(3)] == [0, 0, 0]
    assert tried == ["2048M swappiness=0"]
    assert sum("swappiness" in r.getMessage() for r in caplog.records) == 1


def test_a_kernel_without_memory_reclaim_says_so_once_and_asks_nothing(
    host, caplog
):  # Linux 5.15, as Ubuntu 22.04 runs, has no memory.reclaim to write.
    (host / "memory.reclaim").unlink()
    with caplog.at_level(logging.INFO):
        assert [huge_pages.make_room(2048) for _ in range(3)] == [0, 0, 0]
    assert not (host / "memory.reclaim").exists()
    said = [r for r in caplog.records if "huge pages" in r.getMessage()]
    assert [r.levelno for r in said] == [logging.WARNING]
    assert "memory.reclaim (Linux 5.19)" in said[0].getMessage()


def test_reclaims_that_gain_nothing_back_off_doubling_to_an_hour(host):
    assert [huge_pages.make_room(2048) for _ in range(10)] == [2048] + [0] * 9
    for pause in (60, 120, 240, 480, 960, 1920, 3600, 3600):
        host_clock[0] += pause - 1
        assert huge_pages.make_room(2048) == 0
        host_clock[0] += 1
        assert huge_pages.make_room(2048) > 0
    assert len(written(host)) == 9


def test_a_reclaim_that_gains_ends_the_back_off(host, monkeypatch):
    (host / "MEMINFO").write_text(MEMINFO.replace("8112496", "81124960"))
    huge_pages.make_room(2048)
    host_clock[0] += 60
    huge_pages.make_room(2048)
    write = type(huge_pages.RECLAIM).write_text
    frees(host, monkeypatch, 1024)
    host_clock[0] += 120
    assert huge_pages.make_room(2048) == 2048
    monkeypatch.setattr(type(huge_pages.RECLAIM), "write_text", write)
    (host / "BUDDY").write_text(FULL)
    host_clock[0] += 1
    assert huge_pages.make_room(2048) == 2048  # Gained nothing: 60 s again.
    host_clock[0] += 59
    assert huge_pages.make_room(2048) == 0
    host_clock[0] += 1
    assert huge_pages.make_room(2048) == 2048


def test_no_more_than_the_hosts_memory_is_asked_in_10_minutes(host, monkeypatch):
    frees(host, monkeypatch, 1024)
    asked = []
    for _ in range(5):
        (host / "BUDDY").write_text(FULL)
        (host / "MEMINFO").write_text(MEMINFO)
        asked.append(huge_pages.make_room(2048))
        host_clock[0] += 60
    assert asked == [2048, 2048, 2048, 7922 - 3 * 2048, 0]
    host_clock[0] += 600
    (host / "BUDDY").write_text(FULL)
    (host / "MEMINFO").write_text(MEMINFO)
    assert huge_pages.make_room(2048) == 2048


def test_a_round_is_counted_from_when_it_ended_however_long_the_write_took(
    host, monkeypatch
):
    """Two rounds a boot, the first write slow: the second is not forgotten with it."""
    frees(host, monkeypatch, 0)
    freed, took = type(huge_pages.RECLAIM).write_text, [250.0, 10.0] * 3

    def slow(self, text):
        freed(self, text)
        host_clock[0] += took.pop(0)

    monkeypatch.setattr(type(huge_pages.RECLAIM), "write_text", slow)
    asked, start = [], host_clock[0]
    for at in (0, 300, 600):
        host_clock[0] = max(host_clock[0], start + at)
        (host / "BUDDY").write_text(FULL)
        (host / "MEMINFO").write_text(MEMINFO)
        asked.append(huge_pages.make_room(2048))
    # The third boot begins 600 s after the first began, 350 s after its rounds ended.
    assert asked == [4096, 7922 - 4096, 0]


def test_a_boot_that_finds_another_reclaiming_does_not_wait(host):
    with huge_pages._room:
        assert huge_pages.make_room(2048) == 0
    assert written(host) == []


def test_nothing_is_written_with_the_blocks_free_or_the_owner_against(
    host, monkeypatch
):
    (host / "BUDDY").write_text(ROOMY)
    assert huge_pages.make_room(512) == 0
    (host / "BUDDY").write_text(FULL)
    monkeypatch.setenv(huge_pages.OFF, "0")
    assert huge_pages.make_room(512) == 0
    monkeypatch.delenv(huge_pages.OFF)
    (host / "THP").write_text("always madvise [never]\n")
    assert huge_pages.make_room(512) == 0
    assert (host / "memory.reclaim").read_text() == ""


def test_a_reclaim_the_kernel_refuses_does_not_stop_the_boot(host, monkeypatch):
    def refused(self, text):
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(type(huge_pages.RECLAIM), "write_text", refused)
    assert huge_pages.make_room(2048) == 0


def test_a_reclaim_short_of_its_ask_still_counts(host, monkeypatch):
    def short(self, text):  # memory.reclaim says EAGAIN when it got less.
        write(self, text)
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    write = type(huge_pages.RECLAIM).write_text
    monkeypatch.setattr(type(huge_pages.RECLAIM), "write_text", short)
    assert huge_pages.make_room(2048) == 2048
    assert huge_pages.make_room(2048) == 0


def test_a_boot_makes_room_before_the_jailer(given, host, monkeypatch):  # noqa
    asked = []
    monkeypatch.setattr(huge_pages, "make_room", lambda mib: asked.append(mib))
    monkeypatch.setattr(fc, "_run", lambda *argv: asked.append(argv[0]))
    asyncio.run(given.ensure_instance(replace(RESTORE, restore=False)))
    assert asked.index(256) < asked.index(given.jailer)


def test_a_restore_makes_no_room(given, host, monkeypatch):  # noqa: F811
    asked = []
    monkeypatch.setattr(huge_pages, "make_room", lambda mib: asked.append(mib))
    monkeypatch.setattr(fc, "_run", lambda *argv: asked.append(argv[0]))
    asyncio.run(given.ensure_instance(RESTORE))
    assert given.jailer in asked and 256 not in asked
