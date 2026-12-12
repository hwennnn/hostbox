"""hostboxd's side of Firecracker's `Uffd` handshake, against a stand-in VMM that
sends its userfaultfd as Firecracker does: the pages the load touches are served
from the image, and the rest written around them, its holes unmapped."""

import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from hostbox.runtime import firecracker as fc
from hostbox.runtime import userfault

MIB = 2**20
LINUX = pytest.mark.skipif(sys.platform != "linux", reason="a userfaultfd is Linux's")


@LINUX
def test_a_handshake_that_holds_no_userfaultfd_is_refused_at_once(tmp_path):
    """A VMM that sends a pipe, which a read would wait on for ever, is refused."""
    (stop, told), (empty, kept) = os.pipe(), os.pipe()
    listener, got, vmm = userfault.listen(tmp_path), [], socket.socket(socket.AF_UNIX)
    vmm.connect(str(tmp_path / userfault.NAME))
    said = [{"base_host_virt_addr": 2**32, "size": 4 * MIB, "offset": 0}]
    socket.send_fds(vmm, [json.dumps(said).encode()], [empty])
    os.write(told, b".")
    serving = threading.Thread(target=lambda: got.append(pytest.raises(
        OSError, userfault.serve, listener, empty, 4 * MIB, os.getuid(), stop)),
        daemon=True)  # fmt: skip
    serving.start()
    serving.join(5)
    assert got and "no userfaultfd" in str(got[0].value)
    for descriptor in (stop, told, empty, kept, vmm.detach(), listener.detach()):
        os.close(descriptor)


@LINUX
@pytest.mark.parametrize("case", ["another uid", "silent", "stopped"])
def test_a_vmm_that_connects_and_sends_nothing_ends_the_handshake_in_time(
    tmp_path, monkeypatch, case
):
    """Another uid is refused before any read, and a silent VMM at the deadline, or
    at once when the resume stops."""
    monkeypatch.setattr(userfault, "HANDSHAKE_SECONDS", 1 if case == "silent" else 30)
    (stop, told), got = os.pipe(), []
    listener, vmm = userfault.listen(tmp_path), socket.socket(socket.AF_UNIX)
    vmm.connect(str(tmp_path / userfault.NAME))
    whose, begun = os.getuid() + (case == "another uid"), time.monotonic()
    serving = threading.Thread(target=lambda: got.append(pytest.raises(
        OSError, userfault.serve, listener, stop, 4 * MIB, whose, stop)),
        daemon=True)  # fmt: skip
    serving.start()
    if case == "stopped":
        time.sleep(0.2)
        os.write(told, b".")
    serving.join(5)
    assert got, "the handshake still waits"
    took, said = time.monotonic() - begun, str(got[0].value)
    assert (took < 1.5 if case == "silent" else took < 0.5), took
    assert {"another uid": "another uid", "silent": "sent no", "stopped": "stopped"}[
        case] in said, said  # fmt: skip
    for descriptor in (stop, told, vmm.detach(), listener.detach()):
        os.close(descriptor)


@LINUX
def test_a_stand_in_vmm_gets_the_image_its_load_wrote_and_no_page_of_its_holes(
    tmp_path,
):
    image = tmp_path / "mem"
    image.write_bytes(os.urandom(MIB) + bytes(2 * MIB) + os.urandom(MIB))
    held = os.open(image, os.O_RDWR)
    assert fc._sparse(held) == 2 * MIB
    listener, (stop, told), got = userfault.listen(tmp_path), os.pipe(), []
    serving = threading.Thread(target=lambda: got.append(userfault.serve(
        listener, held, 4 * MIB, os.getuid(), stop)))  # fmt: skip
    serving.start()
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", VMM, str(tmp_path / userfault.NAME)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        assert child.stdout.readline() == "loaded\n"
        os.write(told, b".")
        serving.join(10)
        (pid, spans, pages), = got
        assert pid == child.pid and len(pages) == 2
        process = os.open(f"/proc/{child.pid}", os.O_RDONLY | os.O_DIRECTORY)
        fc._owned(process, spans, image, pages)
        os.close(process)
        smaps = Path(f"/proc/{child.pid}/smaps").read_text()
        block = smaps[smaps.index(f"{spans[0][0]:x}-") :]
        assert 2048 <= int(re.search(r"^Rss:\s+(\d+) kB", block, re.M)[1]) <= 2052
        child.stdin.write("\n")
        child.stdin.flush()
        want = bytearray(image.read_bytes())
        want[2 * MIB : 2 * MIB + 5] = b"wrote"
        assert child.stdout.readline().strip() == hashlib.sha256(want).hexdigest()
    finally:
        child.kill()
        child.wait()
        listener.close()
        for descriptor in (stop, told, held):
            os.close(descriptor)


# Firecracker's side of the handshake, with a userfaultfd of user faults alone.
VMM = """
import ctypes, fcntl, hashlib, json, mmap, os, platform, socket, struct, sys
libc = ctypes.CDLL(None, use_errno=True)
number = {"x86_64": 323, "aarch64": 282}[platform.machine()]
uffd = libc.syscall(number, os.O_CLOEXEC | os.O_NONBLOCK | 1)
assert uffd >= 0, ctypes.get_errno()
fcntl.ioctl(uffd, 0xC018AA3F, bytearray(struct.pack("QQQ", 0xAA, 0, 0)))
m = mmap.mmap(-1, 4 << 20)
low = ctypes.addressof(ctypes.c_char.from_buffer(m))
fcntl.ioctl(uffd, 0xC020AA00, bytearray(struct.pack("QQQQ", low, 4 << 20, 1, 0)))
s = socket.socket(socket.AF_UNIX)
s.connect(sys.argv[1])
said = [{"base_host_virt_addr": low, "size": 4 << 20, "offset": 0, "page_size": 4096}]
socket.send_fds(s, [json.dumps(said).encode()], [uffd])
m[100]
m[2 << 20 : (2 << 20) + 5] = b"wrote"
print("loaded", flush=True)
sys.stdin.readline()
print(hashlib.sha256(m[:]).hexdigest(), flush=True)
"""
