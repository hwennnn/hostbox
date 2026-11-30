import gzip
import io
import json
import random
import socket
import threading
import time
import zlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest

from hostbox.client.client import Client, HostboxError, machine_path

SEEN_HEADERS = ("Authorization", "Host", "Content-Type", "Idempotency-Key",
                "X-Confirm-Delete")  # fmt: skip
JSON, PACKED = b'{"z": 1}', zlib.compressobj(wbits=-15)
RAW = PACKED.compress(JSON) + PACKED.flush()
ANSWERS = {
    "/png": (200, "image/png", b"\x89PNG"), "/none": (204, None, b""),
    "/bad": (502, "text/plain", b"bad gateway"),
    "/gzip": (200, "gzip", gzip.compress(JSON)),
    "/deflate": (200, "deflate", zlib.compress(JSON)), "/raw": (200, "deflate", RAW),
    "/both": (200, "gzip, Deflate", zlib.compress(gzip.compress(JSON))),
    "/gzpng": (200, "gzip", gzip.compress(b"\x89PNG")),
    "/br": (200, "br", b"\x0b\x02"), "/broken": (200, "gzip", b"\x1f\x8bjunk"),
    "/text": (200, "application/json", b"not json"),
    "/latin": (200, "application/json", b"\xff"),
}  # fmt: skip
EARLY = b"HTTP/1.1 103 Early Hints\r\nLink: </x>\r\n\r\n" * 2
EARLY += b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n" + JSON
BROKEN = {
    "/close": b"", "/ssh": b"SSH-2.0-OpenSSH_9.6\r\n",
    "/short": b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\nab",
    "/long": b"HTTP/1.1 200 OK\r\nX: " + b"a" * 300_000 + b"\r\n\r\n",
}  # fmt: skip


class Served(BaseHTTPRequestHandler):
    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        heard = {name: self.headers.get(name) for name in SEEN_HEADERS}
        self.server.seen.append((self.command, self.path, heard, body))
        if self.path.endswith("/hang"):
            time.sleep(1)
        asked = self.path.removeprefix("/at")
        if asked in BROKEN:
            self.wfile.write(BROKEN[asked])
            self.close_connection = True
            return
        status, kind, sent = ANSWERS.get(asked, (200, "application/json", b'{"a": 1}'))
        self.send_response(status)
        if kind in ("gzip", "deflate", "br", "gzip, Deflate"):
            self.send_header("Content-Encoding", kind)
            kind = "image/png" if asked == "/gzpng" else "application/json"
        if kind:
            self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(sent)))
        self.end_headers()
        self.wfile.write(sent)

    do_GET = do_POST = do_DELETE = do_PUT = answer

    def log_message(self, *_):
        pass


@pytest.fixture
def served():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Served)
    server.seen = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()


def both(url: str, token: str | None = "hbo_t") -> list[Client]:
    plain, through = Client(url, token), Client(url, token, httpx.HTTPTransport())
    assert plain.plain and not through.plain
    return [plain, through]


def outcome(call, *given, **named):
    try:
        return call(*given, **named)
    except HostboxError as error:
        return error.status, error.error
    except ValueError as error:  # what connect takes as no hostbox's answer
        return type(error).__name__


REQUESTS = [
    lambda c: c.request("GET", "/v1/machines", params={
        "metadata": ["k:a b", "é/+&"], "cursor": None, "wait": True, "limit": 0,
    }),  # fmt: skip
    lambda c: c.request("POST", "/v1/machines/m%2Fn/exec", body={"command": ["é"]},
                        key="k-1"),  # fmt: skip
    lambda c: c.request("DELETE", "/v1/machines/m", confirm="m"),
    lambda c: c.request("PUT", "/v1/secrets/s"),
    lambda c: c.request("GET", "/png"),
    lambda c: c.request("GET", "/none"),
    lambda c: c.request("GET", "/bad"),
    lambda c: c.request("POST", "/v1/machines", body={"name": "\udcff"}),
]


def test_an_http_host_hears_what_httpx_would_send_and_answers_alike(served):
    url = f"http://127.0.0.1:{served.server_address[1]}"
    for prefix in ("", "/at/"):
        for send in REQUESTS:
            said = []
            for client in both(url + prefix):
                served.seen.clear()
                said.append((outcome(send, client), served.seen[:]))
            assert said[0] == said[1]


@pytest.mark.parametrize("token", ["a\nb", "a ", "a\x00b", "é", "a\x1fb"])
def test_a_header_http_refuses_is_refused_alike(served, token):
    url = f"http://127.0.0.1:{served.server_address[1]}"
    said = [outcome(Client.host, c) for c in both(url, token)]
    assert said[0] == said[1] and (said[0] == {"a": 1}) == (token == "a\x1fb")


def test_no_answer_and_no_listener_are_said_alike(served):
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{closed.getsockname()[1]}"
    said = [outcome(lambda c=c: c.request("GET", "/", budget=0)) for c in both(url)]
    assert said[0] == said[1] and "refused" in said[0][1]["message"]
    url = f"http://127.0.0.1:{served.server_address[1]}"
    hung = [outcome(lambda c=c: c.request("POST", "/hang", timeout=0.2))
            for c in both(url)]  # fmt: skip
    assert hung[0] == hung[1] and "timed out" in json.dumps(hung[0])


def test_a_compressed_or_unreadable_answer_is_read_alike(served):
    url = f"http://127.0.0.1:{served.server_address[1]}"
    read = {}
    for asked in ("/gzip", "/deflate", "/raw", "/both", "/gzpng", "/br", "/broken",
                  "/text", "/latin"):  # fmt: skip
        said = [outcome(c.request, "GET", asked) for c in both(url)]
        assert said[0] == said[1], asked
        read[asked] = said[0]
    assert [read[x] for x in ("/gzip", "/deflate", "/raw", "/both")] == [{"z": 1}] * 4
    assert read["/gzpng"] == b"\x89PNG" and read["/latin"] == "UnicodeDecodeError"
    assert read["/br"][1]["code"] == read["/broken"][1]["code"] == "internal"


@pytest.mark.parametrize("asked", BROKEN)
def test_what_is_not_http_is_said_as_the_clients_own_error(served, asked):
    """RemoteDisconnected, BadStatusLine, IncompleteRead, and LineTooLong: each an
    HTTPException, as ConnectionRefusedError and TimeoutError above are OSErrors."""
    url = f"http://127.0.0.1:{served.server_address[1]}"
    said = [outcome(c.request, "GET", asked, budget=0) for c in both(url)]
    kinds = [(status, error["code"], error["retryable"]) for status, error in said]
    assert kinds[0] == kinds[1] == (None, "host_unavailable", True)


def test_a_request_is_sent_once_where_a_resend_could_run_it_twice(served):
    url = f"http://127.0.0.1:{served.server_address[1]}"
    for client in both(url):
        served.seen.clear()
        assert outcome(client.request, "POST", "/close")[1]["retryable"] is False
        assert len(served.seen) == 1


PLAIN = ["http://127.0.0.1:8817", "http://localhost:1/at/", "HTTP://Example.COM:80/a",
         "http://example.com./x", "http://h:9/p%2Fq/a_b~c.d", "http://10.0.0.1",
         "http://h:1/.x/"]
NOT_PLAIN = [
    "https://h", "http://alice:pw@h:1", "http://h:1/a b", "http://h:1/café",
    "http://café.com", "http://[::1]:1", "http://h:1/?q", "http://h:1/#f",
    "http://h:1/a/./b", "http://h:1/a/../b", "http://h:1//a", "http://h:1/a%zz",
    "http://h:1/a;b", "http://010.0.0.1", "http://1234", "http://h_x:1",
    "http://h:99999", "http://h:1/a\tb",
]  # fmt: skip


class Wire:
    sent = b""

    def settimeout(self, _):
        pass

    def sendall(self, data):
        self.sent += bytes(data)

    def makefile(self, *_):
        return io.BytesIO(b"HTTP/1.1 204 No Content\r\n\r\n")

    def close(self):
        pass


@pytest.mark.parametrize("url", PLAIN + NOT_PLAIN)
def test_the_plain_path_takes_only_what_it_sends_as_httpx_would(monkeypatch, url):
    assert (Client(url, "t").plain is not None) == (url in PLAIN)
    assert Client(url, "t", httpx.MockTransport(lambda _: None)).plain is None
    if url in NOT_PLAIN:
        return
    wire, seen = Wire(), []
    monkeypatch.setattr(HTTPConnection, "connect", lambda c: setattr(c, "sock", wire))
    Client(url, "t").request("GET", "/v1/m/a%2F.b", budget=0)
    heard = dict(line.split(": ", 1) for line in wire.sent.decode().split("\r\n")[1:-2])
    answer = httpx.MockTransport(lambda request: (seen.append(request),
                                                  httpx.Response(204))[1])  # fmt: skip
    Client(url, "t", answer).request("GET", "/v1/m/a%2F.b", budget=0)
    target = wire.sent.split(b" ")[1]
    assert (target, heard["Host"]) == (seen[0].url.raw_path, seen[0].headers["host"])


def test_an_address_the_plain_path_refuses_hears_what_httpx_sends(served):
    port = served.server_address[1]
    for url in (f"http://127.0.0.1:{port}/a b", f"http://127.0.0.1:{port}/café",
                f"http://alice:pw@127.0.0.1:{port}"):  # fmt: skip
        said = []
        forced = Client(url, "hbo_t", httpx.HTTPTransport())
        for client in (Client(url, "hbo_t"), forced):
            served.seen.clear()
            said.append((outcome(client.host), served.seen[:]))
        assert said[0] == said[1] and Client(url, "hbo_t").plain is None
    assert said[0][1][0][2]["Authorization"].startswith("Basic ")


def test_random_names_paths_and_params_are_heard_alike(served):
    url, draw = f"http://127.0.0.1:{served.server_address[1]}", random.Random(250)
    pool = "aZ09-._~/%?#&=+ :;@!$'()*,é\x00\x7f"
    word = lambda: "".join(draw.choices(pool, k=draw.randint(0, 6)))  # noqa: E731
    for _ in range(60):
        name = draw.choice([".", "..", word()])
        params = {word(): [word(), draw.choice([True, None, 0])] for _ in range(2)}
        params["path"] = word()
        said = []
        for client in both(url):
            served.seen.clear()
            path = f"{machine_path(name)}/files"
            got = outcome(client.request, "GET", path, params=params)
            said.append((got, served.seen[:]))
        assert said[0] == said[1], name


def test_an_answer_before_the_answer_is_passed_over_alike(served, monkeypatch):
    """A proxy may send 103 first: the result is the answer after it, on both paths,
    or a command that ran would be said to have failed."""
    monkeypatch.setitem(BROKEN, "/early", EARLY)
    url = f"http://127.0.0.1:{served.server_address[1]}"
    said = [outcome(c.request, "POST", "/early") for c in both(url)]
    assert said[0] == said[1] == {"z": 1}


def test_a_coding_httpx_asked_for_is_read_by_httpx():
    """The plain path asks for none. What httpx asked for and undid is its answer."""
    import httpx

    def answer(request):
        assert "zstd" in request.headers["accept-encoding"]
        return httpx.Response(200, json={"z": 1}, headers={"content-encoding": "zstd"})

    asks = {"accept-encoding": "gzip, deflate, zstd"}
    client = Client("http://h:1", "hbo_t", transport=httpx.MockTransport(answer))
    client._http.headers.update(asks)
    assert client.request("GET", "/x") == {"z": 1}
