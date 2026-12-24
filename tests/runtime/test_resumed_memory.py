"""A resume writes the paused guest's memory back onto itself, so the VMM owns every
page before the guest runs, and no packet reaches the guest while it does."""

import asyncio
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_microvm_net import PROXIED, SPEC
from test_torn_image import kept, resume

from hostbox.runtime import firecracker as fc

MIB = 2**20
SPANS = [(0x100000000, 0x108000000, 0), (0x200000000, 0x208000000, 0x8000000)]
MAPS = """aaaa0000-aaab0000 r-xp 00000000 fe:01 77 /firecracker
aaab0000-aaab2000 rw-p 00010000 fe:01 77 /firecracker
100000000-108000000 rw-p 00000000 07:00 131 /mem (deleted)
ffff0000-ffff1000 rw-p 00000000 00:00 0
200000000-208000000 rw-p 08000000 07:00 131 /mem (deleted)
"""


def test_the_guests_memory_is_the_mappings_of_one_file_that_add_up_to_it():
    assert fc._guest_spans(MAPS, 256 * MIB) == SPANS
    assert fc._guest_spans(MAPS, 128 * MIB) == []
    assert fc._guest_spans(MAPS, 0x10000) == []


def stood_in(runtime, monkeypatch, tmp_path, maps, pids="4242"):
    """A VMM in the instance's cgroup with these mappings, and a Firecracker API that
    answers every call."""
    monkeypatch.setattr(fc, "PROC", tmp_path / "proc")
    launch = runtime._launch

    def launched(vm, spec):
        launch(vm, spec)
        runtime._group(vm).mkdir(parents=True)
        (runtime._group(vm) / "cgroup.procs").write_text(pids)
        for pid in ("4241", "4242", "4243"):  # 4243: the number, now another's
            (tmp_path / "proc" / pid).mkdir(parents=True)
            (tmp_path / "proc" / pid / "maps").write_text(
                maps if pid != "4243" else MAPS
            )
            group = fc.SLICE.name if pid != "4243" else "user.slice"
            (tmp_path / "proc" / pid / "cgroup").write_text(f"0::/{group}/{vm.uid}\n")

    monkeypatch.setattr(runtime, "_launch", launched)
    monkeypatch.setattr(runtime, "_api", lambda *_: asyncio.sleep(0))
    monkeypatch.setattr(runtime, "_alive", lambda vm: True)
    runtime.grant = lambda secret: None
    kept(runtime, "m-a")


@pytest.mark.parametrize(
    "network", [PROXIED.network, SPEC.network], ids=["wired", "unwired"]
)
def test_a_resume_owns_the_guests_memory_with_its_network_held_before_it_runs(
    runtime, monkeypatch, tmp_path, network
):
    told, ran = [], fc._run
    stood_in(runtime, monkeypatch, tmp_path, MAPS)
    monkeypatch.setattr(fc, "_run", lambda *argv: told.append(argv[3:]) or ran(*argv))
    monkeypatch.setattr(fc, "_owned", lambda _, s, _i: told.append(("owned", s)))

    async def api(vm, method, path, body):
        told.append((method, path))

    monkeypatch.setattr(runtime, "_api", api)
    vm = resume(runtime, network)
    held = ("filter", "del", "dev", "veth0", "ingress")
    let_in = ("filter", "add", "dev", "veth0", "ingress", "matchall", "action",
              "mirred", "egress", "redirect", "dev", "tap0")  # fmt: skip
    steps = [("PUT", "/snapshot/load"), ("owned", SPANS), ("PATCH", "/vm")]
    if vm.net is not None:
        steps = [held, *steps[:2], held, let_in, steps[2]]
    assert told == steps
    assert vm.phase == "ready"


def test_a_resume_with_no_mapping_found_goes_on_and_says_so(
    runtime, monkeypatch, tmp_path, caplog
):
    other = MAPS.replace(" 131 ", " 13 ", 1)
    stood_in(runtime, monkeypatch, tmp_path, other, pids="4241\n4242\n")
    assert resume(runtime, SPEC.network).phase == "ready"
    assert "m-a: no mapping of its memory image was found" in caplog.text


@pytest.mark.skipif(sys.platform != "linux", reason="writes another process's memory")
def test_writing_a_mapping_back_keeps_its_bytes_and_makes_them_its_own(
    tmp_path, monkeypatch
):
    """A hole of a suspend's image is written as zeros and never read: a read of it
    would fill the page cache with pages of zeros only to copy them."""
    image = tmp_path / "mem"
    image.write_bytes(os.urandom(MIB) + bytes(2 * MIB) + os.urandom(MIB))
    descriptor = os.open(image, os.O_RDWR)
    try:
        assert fc._sparse(descriptor) == 2 * MIB
    finally:
        os.close(descriptor)
    read, preadv = [], os.preadv
    monkeypatch.setattr(fc.os, "preadv", lambda fd, views, at: read.append(at) or
                        preadv(fd, views, at))  # fmt: skip
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", HOLDER, str(image)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert child.stdout.readline() == "mapped\n"
        maps = Path(f"/proc/{child.pid}/maps").read_text()
        spans = fc._guest_spans(maps, 4 * MIB)
        assert len(spans) == 1
        process = os.open(f"/proc/{child.pid}", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fc._owned(process, spans, image)
        finally:
            os.close(process)
        low = spans[0][0]
        assert read and not [at for at in read if low + MIB <= at < low + 3 * MIB]
        smaps = Path(f"/proc/{child.pid}/smaps").read_text()
        block = smaps[smaps.index(f"{spans[0][0]:x}-") :]
        assert re.search(r"^Anonymous:\s+4096 kB", block, re.M), block[:600]
        child.stdin.write("\n")
        child.stdin.flush()
        said = child.stdout.readline().strip()
        assert said == hashlib.sha256(image.read_bytes()).hexdigest()
    finally:
        child.kill()
        child.wait()


HOLDER = """
import hashlib, mmap, sys
with open(sys.argv[1], "rb") as f:
    m = mmap.mmap(f.fileno(), 0, flags=mmap.MAP_PRIVATE,
                  prot=mmap.PROT_READ | mmap.PROT_WRITE)
print("mapped", flush=True)
sys.stdin.readline()
print(hashlib.sha256(m[:]).hexdigest(), flush=True)
"""


def test_a_resume_retried_after_its_guest_may_run_copies_no_memory_again(
    runtime, monkeypatch, tmp_path
):
    """Once the network is let in or the vCPUs resumed, the guest may write its
    memory; a copy then would put back what it overwrote. The record says the memory
    is owned before either, so a retry after a lost answer goes on from there."""
    copies, lost = [], ["once"]
    stood_in(runtime, monkeypatch, tmp_path, MAPS)
    monkeypatch.setattr(fc, "_owned", lambda *given: copies.append(given))

    async def api(vm, method, path, body):
        if path == "/vm" and lost:
            lost.clear()
            raise fc.base.RuntimeUnavailable("the answer was lost")

    monkeypatch.setattr(runtime, "_api", api)
    with pytest.raises(fc.base.RuntimeUnavailable):
        resume(runtime, SPEC.network)
    assert runtime._read("i-restore").phase == "owned" and len(copies) == 1
    assert resume(runtime, SPEC.network).phase == "ready" and len(copies) == 1


def test_a_short_write_back_goes_on_until_every_byte_is_written(tmp_path, monkeypatch):
    (tmp_path / "proc" / "7").mkdir(parents=True)
    memory = os.urandom(20)
    (tmp_path / "proc" / "7" / "mem").write_bytes(memory)
    monkeypatch.setattr(fc, "PROC", tmp_path / "proc")
    wrote, pwrite = [], os.pwrite
    monkeypatch.setattr(fc.os, "pwrite", lambda fd, data, at: wrote.append(
        (at, bytes(data[:3]))) or pwrite(fd, data[:3], at))  # fmt: skip
    process = os.open(tmp_path / "proc" / "7", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fc._owned(process, [(0, 20, 0)])
    finally:
        os.close(process)
    assert b"".join(data for _, data in sorted(wrote)) == memory
    assert [at for at, _ in wrote] == list(range(0, 20, 3))


def test_a_process_no_longer_the_instances_has_no_memory_written(
    runtime, monkeypatch, tmp_path, caplog
):
    """A number in cgroup.procs may name another process by the time it is read: the
    write back holds the process's /proc folder and checks its cgroup first."""
    copies = []
    other = MAPS.replace(" 131 ", " 13 ", 1)
    stood_in(runtime, monkeypatch, tmp_path, other, pids="4243\n")
    monkeypatch.setattr(fc, "_owned", lambda *given: copies.append(given))
    assert resume(runtime, SPEC.network).phase == "ready" and copies == []
    assert "m-a: no mapping of its memory image was found" in caplog.text


def test_missing_image_closes_the_open_memory_descriptor(tmp_path, monkeypatch):
    files = Mock(O_RDWR=os.O_RDWR, O_CLOEXEC=os.O_CLOEXEC)
    files.open.side_effect = [42, FileNotFoundError()]
    monkeypatch.setattr(fc, "os", files)
    with pytest.raises(FileNotFoundError):
        fc._owned(1, SPANS, tmp_path / "missing", fresh=set())
    files.close.assert_called_once_with(42)
