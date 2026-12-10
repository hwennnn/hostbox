import struct

import pytest

from hostbox.desktop.rfb import Inbound, Refused

HELLO = b"RFB 003.008\n" + b"\x01" + b"\x00"
# What the viewer page asks for: ZRLE, CopyRect, raw, and DesktopSize.
ENCODINGS = struct.pack(">BxHiiii", 2, 4, 16, 1, 0, -223)
UPDATE = struct.pack(">BBHHHH", 3, 1, 0, 0, 1280, 800)
KEY = struct.pack(">BBxxI", 4, 1, 0x61)
POINTER = struct.pack(">BBHH", 5, 1, 10, 20)
CLIP = struct.pack(">BxxxI", 6, 5) + b"hello"
QEMU_KEY = struct.pack(">BBHII", 255, 0, 1, 0x61, 30)
SIZE = struct.pack(">BxHHBx", 251, 800, 600, 1) + bytes(16)
INPUT = KEY + POINTER + CLIP + QEMU_KEY + SIZE


def fed(chunks, may_act: bool) -> bytes:
    inbound = Inbound()
    return b"".join(inbound.feed(chunk, may_act) for chunk in chunks)


def test_a_viewer_that_may_not_act_reaches_the_guest_without_its_input():
    stream = HELLO + ENCODINGS + UPDATE + INPUT + UPDATE
    passed = fed([stream], False)
    assert passed == b"RFB 003.008\n\x01\x01" + ENCODINGS + UPDATE + UPDATE


def test_input_split_across_frames_is_still_dropped():
    stream = HELLO + ENCODINGS + UPDATE + INPUT + UPDATE
    one_byte_at_a_time = [stream[i : i + 1] for i in range(len(stream))]
    assert fed(one_byte_at_a_time, False) == fed([stream], False)
    halves = [stream[:len(HELLO) + 3], stream[len(HELLO) + 3 : -5], stream[-5:]]
    assert fed(halves, False) == fed([stream], False)


def test_a_viewer_that_may_act_sends_its_input_whole():
    stream = HELLO + ENCODINGS + INPUT + UPDATE
    assert fed([stream], True) == b"RFB 003.008\n\x01\x01" + stream[len(HELLO):]


def test_control_is_read_per_message():
    inbound = Inbound()
    inbound.feed(HELLO, False)
    assert inbound.feed(KEY[:3], True) == b""
    assert inbound.feed(KEY[3:] + KEY, False) == b""
    assert inbound.feed(KEY, True) == KEY


def test_a_viewer_cannot_make_the_other_viewers_disconnect():
    assert fed([b"RFB 003.008\n\x01\x00"], False).endswith(b"\x01")


@pytest.mark.parametrize("stream", [
    b"RFB 004.000\n",
    b"RFB 003.008\n\x02",
    HELLO + b"\x07",
    HELLO + struct.pack(">BB", 255, 1),
    HELLO + struct.pack(">Bxxxi", 6, -(2**31)),
    HELLO + struct.pack(">BxxxI", 6, 2**21),
])
def test_what_the_relay_cannot_read_ends_the_connection(stream):
    with pytest.raises(Refused):
        fed([stream], True)
