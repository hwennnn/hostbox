"""Firecracker's `Uffd` backend maps the guest's memory anonymous and hands its
userfaultfd here, which serves each page the load touches from the image and then
lets the range go, so the rest is written onto huge pages, its holes unmapped."""

import ctypes
import fcntl
import json
import mmap
import os
import select
import socket
import stat
import struct
import time
from contextlib import suppress
from pathlib import Path

DEVICE, NAME, PAGE = Path("/dev/userfaultfd"), "uffd", mmap.PAGESIZE
# _IOR(0xAA, 1, 16) and _IOWR(0xAA, 3, 40), alike on x86_64 and arm64.
UNREGISTER, COPY, PAGEFAULT, MESSAGE = 0x8010AA01, 0xC028AA03, 0x12, 32
HANDSHAKE_SECONDS = 30


def listen(jail: Path) -> socket.socket:
    """A socket in the jail that any uid may connect to: `serve` takes the VMM's
    uid alone. Its mode is changed through the node held, checked as a socket."""
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM | socket.SOCK_CLOEXEC)
    listener.bind(str(jail / NAME))
    held = os.open(jail / NAME, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISSOCK(os.fstat(held).st_mode):
            raise OSError(f"{NAME} is not the socket bound")
        os.chmod(f"/proc/self/fd/{held}", 0o666)
    finally:
        os.close(held)
    listener.listen(1)
    return listener


def serve(listener: socket.socket, image: int, size: int, uid: int, stop: int
          ) -> tuple[int, list[tuple[int, int, int]], set[int]]:  # fmt: skip
    """Takes the handshake of the VMM of `uid`, within one deadline and only until
    `stop`, its uid checked before any read, serves each fault from the image
    until `stop` is readable, and lets the regions go. Raises OSError otherwise, or
    returns the VMM's pid, its memory as (low, high, offset in the image), and the
    pages served, which hold what the load wrote."""
    deadline = time.monotonic() + HANDSHAKE_SECONDS
    _ready(listener, stop, deadline)
    with listener.accept()[0] as peer:
        pid, peer_uid, _ = struct.unpack("3i", peer.getsockopt(
            socket.SOL_SOCKET, socket.SO_PEERCRED, 12))  # fmt: skip
        if peer_uid != uid:
            raise OSError(f"the handshake came from another uid, {peer_uid}")
        peer.setblocking(False)
        while True:
            _ready(peer, stop, deadline)
            with suppress(BlockingIOError):
                said, fds, _, _ = socket.recv_fds(peer, 2**16, 1)
                break
    spans, pages = [], set()
    try:
        kinds = [os.readlink(f"/proc/self/fd/{fd}") for fd in fds]
        if kinds != ["anon_inode:[userfaultfd]"]:
            raise OSError("the handshake held no userfaultfd")
        os.set_blocking(fds[0], False)  # Whatever the VMM reads of it, no read waits.
        for m in json.loads(said):
            low = int(m["base_host_virt_addr"])
            spans.append((low, low + int(m["size"]), int(m["offset"])))
        if sum(high - low for low, high, _ in spans) != size:
            raise OSError(f"the handshake's regions do not add up to {size} bytes")
        _faults(spans, pages, fds[0], image, stop)
        for low, high, _ in spans:
            _ioctl(fds[0], UNREGISTER, struct.pack("QQ", low, high - low))
    except (ValueError, KeyError, TypeError) as why:
        raise OSError(f"the handshake was not understood: {why!r}") from why
    finally:
        for descriptor in fds:
            os.close(descriptor)
    return pid, spans, pages


def _ready(waited: socket.socket, stop: int, deadline: float) -> None:
    """Returns once `waited` is readable, or raises at the deadline or on `stop`."""
    left = max(0, deadline - time.monotonic())
    ready = select.select([waited, stop], [], [], left)[0]
    if waited in ready:
        return
    if stop in ready:
        raise OSError("the resume stopped before the handshake")
    raise OSError("the VMM sent no userfaultfd")


def _faults(spans: list, pages: set[int], uffd: int, image: int, stop: int) -> None:
    buffer = ctypes.create_string_buffer(PAGE)
    view, copy = memoryview(buffer).cast("B"), ctypes.addressof(buffer)
    while True:
        ready = select.select([uffd, stop], [], [])[0]
        try:
            said = os.read(uffd, MESSAGE * 64)
        except BlockingIOError:
            said = b""
        for at in range(0, len(said), MESSAGE):
            page = struct.unpack_from("Q", said, at + 16)[0] & ~(PAGE - 1)
            for low, high, offset in spans:
                if said[at] == PAGEFAULT and low <= page < high:
                    got = os.preadv(image, [view], offset + page - low)
                    view[got:] = bytes(PAGE - got)
                    _ioctl(uffd, COPY, struct.pack("QQQQq", page, copy, PAGE, 0, 0))
                    pages.add(page)
        if stop in ready and not said:
            return


def _ioctl(descriptor: int, request: int, arg: bytes) -> None:
    while True:
        try:
            fcntl.ioctl(descriptor, request, bytearray(arg))
            return
        except BlockingIOError:  # EAGAIN: the VMM's mappings were changing
            continue
        except FileExistsError:  # the page is there already
            return
