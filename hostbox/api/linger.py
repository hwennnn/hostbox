"""Drain unread request bytes so early HTTP responses reach the client."""

import h11
from uvicorn.protocols.http.h11_impl import H11Protocol

LINGER_SECONDS = 2
LINGER_BYTES = 4 * 2**20


class Lingering(H11Protocol):
    """Closes a connection whose request body is still coming in two steps: it
    sends the answer and its own end at once, then drops what still comes, for at
    most `LINGER_SECONDS` and `LINGER_BYTES`, and closes. A close with bytes unread
    resets the connection, and a client still sending would lose the answer."""

    def connection_made(self, transport) -> None:
        super().connection_made(Closing(transport, self))

    def data_received(self, data: bytes) -> None:
        if not self.transport.lingering:
            return super().data_received(data)
        self.transport.dropped += len(data)
        if self.transport.dropped > LINGER_BYTES:
            self.transport.transport.close()

    def eof_received(self) -> None:
        if self.transport.lingering:
            self.transport.transport.close()


class Closing:
    def __init__(self, transport, protocol: Lingering) -> None:
        self.transport, self.protocol, self.lingering = transport, protocol, False
        self.dropped = 0

    def __getattr__(self, name: str):
        return getattr(self.transport, name)

    def is_closing(self) -> bool:
        return self.lingering or self.transport.is_closing()

    def close(self) -> None:
        coming = self.protocol.conn.their_state is h11.SEND_BODY
        if self.lingering or not coming or self.transport.is_closing():
            return self.transport.close()
        self.lingering = True
        self.transport.write_eof()
        self.transport.resume_reading()
        self.protocol.loop.call_later(LINGER_SECONDS, self.transport.close)
