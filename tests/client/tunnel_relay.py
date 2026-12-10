"""Names the served port in each request's Host line, and in an Origin line that
names hostboxd's, and passes the rest through."""

import io
import re

LOOPBACK = re.compile(rb"(?im)^Host: 127\.0\.0\.1:8817\r$")
ORIGIN = re.compile(rb"(?im)^Origin: http://127\.0\.0\.1:8817\r$")
LENGTH = re.compile(rb"(?im)^Content-Length:[ \t]*(\d+)[ \t]*\r$")
CHUNKED = re.compile(rb"(?im)^Transfer-Encoding:.*chunked")


class Received(io.RawIOBase):
    def __init__(self, sock):
        self.sock = sock

    def readable(self):
        return True

    def readinto(self, buffer):
        return self.sock.recv_into(buffer)


def relay(reader, send, named):
    origin = b"Origin: http://" + named.removeprefix(b"Host: ")
    while head := lines(reader):
        send(ORIGIN.sub(origin, LOOPBACK.sub(named, head)))
        if CHUNKED.search(head):
            while size := chunk(reader, send):
                copy(reader, send, size + 2)
            send(lines(reader))
        elif length := LENGTH.search(head):
            copy(reader, send, int(length[1]))


def lines(reader):
    head = line = reader.readline()
    while line not in (b"\r\n", b""):
        head += (line := reader.readline())
    return head


def chunk(reader, send):
    send(line := reader.readline())
    return int(line.split(b";")[0].strip() or b"0", 16)


def copy(reader, send, left):
    while left > 0 and (data := reader.read1(min(left, 65536))):
        send(data)
        left -= len(data)
