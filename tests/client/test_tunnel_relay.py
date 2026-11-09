import io

import pytest
from tunnel_relay import relay

LOOPBACK = b"Host: 127.0.0.1:8817\r"
NAMED = b"Host: 127.0.0.1:40123\r"
BODY = LOOPBACK + b"\nnot a header\r\n"


def posted(host, length=b"Content-Length: %d"):
    head = b"POST /v1/machines HTTP/1.1\r\n" + host
    return head + b"\n" + length % len(BODY) + b"\r\n\r\n" + BODY


def spaced(host):
    return posted(host, b"content-length:\t%d ")


def chunked(host):
    head = b"PUT /v1/machines/m/files HTTP/1.1\r\n" + host
    head += b"\nTransfer-Encoding: chunked\r\n\r\n%x\r\n" % len(BODY)
    return head + BODY + b"\r\n0\r\n\r\n"


def got(host):
    return b"GET /v1/machines HTTP/1.1\r\n" + host + b"\n\r\n"


class Pieces(io.RawIOBase):
    def __init__(self, *pieces):
        self.pieces = [piece for piece in pieces if piece]

    def readable(self):
        return True

    def readinto(self, buffer):
        if not self.pieces:
            return 0
        piece = self.pieces.pop(0)
        size = min(len(buffer), len(piece))
        buffer[:size] = piece[:size]
        if piece[size:]:
            self.pieces.insert(0, piece[size:])
        return size


def relayed(*pieces):
    sent = []
    relay(io.BufferedReader(Pieces(*pieces)), sent.append, NAMED)
    return b"".join(sent)


@pytest.mark.parametrize("first", [posted, spaced, chunked])
def test_each_request_names_the_served_port_wherever_the_reads_split(first):
    stream, want = first(LOOPBACK) + got(LOOPBACK), first(NAMED) + got(NAMED)
    assert want.count(BODY) == 1
    for cut in range(len(stream) + 1):
        assert relayed(stream[:cut], stream[cut:]) == want, cut
