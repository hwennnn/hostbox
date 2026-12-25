"""A suspended microVM's image holds the blocks of its memory that are not zeros:
each run of zero blocks of `mem` is punched out before the image has its name."""

import asyncio
import errno
import os
import sys

import pytest
from test_microvm_net import PROXIED, start

from hostbox.runtime import firecracker as fc

BLOCK = 4096  # st_blksize of the filesystems the tests run on
WRITTEN = {0, 5, 6, 40, 62}  # the blocks the guest wrote, of 64
MEMORY = b"".join(bytes([k + 1] if k in WRITTEN else [0]) * BLOCK for k in range(64))
RUNS = [(1, 4), (7, 33), (41, 21), (63, 1)]  # each run of zero blocks: first, count
LINUX = sys.platform == "linux"
PUNCH = fc._punch


def holes(monkeypatch, cut=None):
    """Each hole asked for, punched where the platform can; the `cut`th one fails."""
    asked = []

    def punching(descriptor, at, length):
        if len(asked) == cut:
            raise OSError(errno.EIO, "cut")
        asked.append((at // BLOCK, length // BLOCK))
        if LINUX:
            PUNCH(descriptor, at, length)

    monkeypatch.setattr(fc, "_punch", punching)
    return asked


def suspended(runtime):
    start(runtime, "i-a", "m-a", PROXIED.network)
    vm = runtime._read("i-a")
    (runtime._jail(vm) / "state").write_bytes(b"state")
    (runtime._jail(vm) / "mem").write_bytes(MEMORY)
    runtime._keep_image(vm)
    return runtime.images / "m-a" / "mem"


def test_a_suspend_punches_each_run_of_zero_blocks_and_keeps_every_byte(
    runtime, monkeypatch
):
    asked = holes(monkeypatch)
    mem = suspended(runtime)
    assert asked == RUNS and mem.read_bytes() == MEMORY
    if LINUX:
        held = mem.stat().st_blocks * 512
        assert held <= len(WRITTEN) * BLOCK, held
        (listed,) = asyncio.run(runtime.list_images())
        files = mem.parent.iterdir()
        assert listed.size_bytes == sum(f.stat().st_blocks * 512 for f in files)


@pytest.mark.parametrize("cut", range(len(RUNS)))
def test_a_pass_cut_anywhere_leaves_the_image_whole_and_the_next_pass_ends_it(
    runtime, monkeypatch, cut
):
    """A hole puts zeros where zeros were: whatever a pass reached reads the same."""
    holes(monkeypatch, cut)
    mem = suspended(runtime)
    assert mem.read_bytes() == MEMORY
    asked = holes(monkeypatch)
    descriptor = os.open(mem, os.O_RDWR)
    try:
        assert fc._sparse(descriptor) == sum(n for _, n in RUNS) * BLOCK
    finally:
        os.close(descriptor)
    assert asked == RUNS and mem.read_bytes() == MEMORY


def test_a_seek_that_fails_but_not_for_the_end_leaves_that_hole_to_be_read(
    tmp_path, monkeypatch
):
    image = tmp_path / "mem"
    image.write_bytes(b"A" * BLOCK + bytes(BLOCK) + b"B" * BLOCK)
    seek = os.lseek

    def seeking(descriptor, at, how):  # the hole is found; where data resumes is not
        if how == os.SEEK_HOLE:
            return BLOCK if at < BLOCK else seek(descriptor, at, how)
        raise OSError(errno.EIO, "read error")

    monkeypatch.setattr(fc.os, "lseek", seeking)
    assert fc._holes(image, 0, 3 * BLOCK) == []  # never ends at the block of Bs

    def ended(descriptor, at, how):  # ENXIO: no data after the hole, so it runs out
        if how == os.SEEK_HOLE:
            return BLOCK if at < BLOCK else 3 * BLOCK
        raise OSError(errno.ENXIO, "no data")

    monkeypatch.setattr(fc.os, "lseek", ended)
    assert fc._holes(image, 0, 3 * BLOCK) == [(BLOCK, 3 * BLOCK)]
