"""What a viewer sends the guest's VNC server, read one RFB client message at a
time, so that a viewer that may not act sends no input whatever its framing."""

import struct

VERSIONS = (b"RFB 003.003\n", b"RFB 003.007\n", b"RFB 003.008\n")
NO_PASSWORD = b"\x01"
SHARED = b"\x01"
MOST = 2**20
# Key, pointer, clipboard, the screen's size, and QEMU's extended key event.
INPUT = frozenset({4, 5, 6, 251, 255})
FIXED = {0: 20, 3: 10, 4: 8, 5: 6, 150: 10}


class Refused(ValueError):
    """A message the relay cannot read, so it cannot know what follows it."""


class Inbound:
    def __init__(self) -> None:
        self.held = bytearray()
        self.stage = "version"

    def feed(self, data: bytes, may_act: bool) -> bytes:
        """The bytes to pass on. `may_act` is read as each message completes."""
        self.held += data
        out = bytearray()
        while (size := self.size()) is not None and len(self.held) >= size:
            message = bytes(self.held[:size])
            del self.held[:size]
            out += self.passed(message, may_act)
        return bytes(out)

    def size(self) -> int | None:
        """The length of the next message, or None until enough of it has come."""
        held = self.held
        if self.stage != "messages":
            return 12 if self.stage == "version" else 1
        if not held:
            return None
        kind = held[0]
        if kind in FIXED:
            return FIXED[kind]
        needs = {2: 4, 6: 8, 248: 9, 251: 8, 255: 2}.get(kind)
        if needs is None:
            raise Refused(f"client message type {kind} is not one hostboxd reads")
        if len(held) < needs:
            return None
        match kind:
            case 2:
                size = 4 + 4 * struct.unpack_from(">H", held, 2)[0]
            case 6:
                size = 8 + abs(struct.unpack_from(">i", held, 4)[0])
            case 248:
                size = 9 + held[8]
            case 251:
                size = 8 + 16 * held[6]
            case _:
                if held[1] != 0:
                    raise Refused(f"QEMU client message {held[1]} is not read")
                size = 12
        if size > MOST:
            raise Refused(f"a client message of {size} bytes is over {MOST}")
        return size

    def passed(self, message: bytes, may_act: bool) -> bytes:
        match self.stage:
            case "version":
                if message not in VERSIONS:
                    raise Refused(f"RFB version {message!r} is not one hostboxd reads")
                self.stage = "init" if message == VERSIONS[0] else "security"
            case "security":
                if message != NO_PASSWORD:
                    raise Refused("the guest's VNC server offers no password")
                self.stage = "init"
            case "init":
                self.stage = "messages"
                return SHARED
            case _ if message[0] in INPUT and not may_act:
                return b""
        return message
