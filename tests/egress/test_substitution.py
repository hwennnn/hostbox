import asyncio
import ssl
from contextlib import suppress

import pytest

from hostbox.egress import authority
from hostbox.egress.proxy import Proxy

LOOP, NO = "127.0.0.1", b"HTTP/1.1 403 Forbidden"
LISTED, OTHER, SECOND = "api.example", "other.example", "second.example"
REAL, KEY = "the-real-value", "hostboxsec_" + "ab" * 16
OTHER_KEY = "hostboxsec_" + "cd" * 16
SECRETS = [
    {"placeholder": KEY, "hosts": [LISTED], "header": "Authorization",
     "value": f"Bearer {REAL}"},
    {"placeholder": OTHER_KEY, "hosts": [OTHER], "header": "X-Api-Key",
     "value": "other-real"},
]  # fmt: skip
ENTRY = dict(machine="m_a", local=LOOP, peer=LOOP, hosts=[LISTED, OTHER, SECOND],
             secrets=SECRETS)  # fmt: skip


@pytest.fixture(scope="module")
def pki():
    """The install's authority, and another one that the upstream servers use."""
    return authority.authority(), authority.authority()


def get(key: str, header: str = "Authorization", extra: str = "") -> bytes:
    return ask_for(f"Host: {LISTED}\r\n{header}: Bearer {key}\r\n{extra}")


def ask_for(fields: str, line: str = "GET / HTTP/1.1") -> bytes:
    return f"{line}\r\n{fields}\r\n".encode("latin-1")


CHUNKED = (b"POST / HTTP/1.1\r\nHost: api.example\r\nTransfer-Encoding: chunked\r\n"
           b"Authorization: Bearer " + KEY.encode() + b"\r\n\r\n"
           b"5\r\nhello\r\n0\r\n\r\n")  # fmt: skip


def run(pki, scenario):
    """A proxy on loopback, where 127.0.0.1 stands in for a public address, and
    an upstream that answers each request with the head it received."""
    ours, theirs = pki

    async def main():
        heard = []
        names = (LISTED, OTHER, SECOND)
        served = {name: authority.server_context(theirs, name) for name in names}
        upstream = authority.server_context(theirs, LISTED)
        upstream.sni_callback = lambda tls, name, _: setattr(
            tls, "context", served[name])  # fmt: skip

        async def answer(reader, writer):
            with suppress(OSError, asyncio.IncompleteReadError):
                while head := await reader.readuntil(b"\r\n\r\n"):
                    if b"chunked" in head:
                        head += await reader.readuntil(b"0\r\n\r\n")
                    heard.append(head)
                    writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n"
                                 % len(head) + head)  # fmt: skip
            writer.close()

        up = await asyncio.start_server(answer, LOOP, 0, ssl=upstream)
        port = up.sockets[0].getsockname()[1]
        trust = ssl.create_default_context(cadata=theirs["cert"])

        async def resolve(host):
            return [LOOP]

        proxy = Proxy(port, resolve, lambda ip: False, trust=trust)
        proxy.set_policy([ENTRY], ours)
        server = await asyncio.start_server(proxy.handle, LOOP, 0)

        async def ask(host, *requests, trusting=ours, name=None):
            """CONNECT, then TLS that trusts one authority, then each request."""
            where = server.sockets[0].getsockname()
            reader, writer = await asyncio.open_connection(*where)
            writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\n\r\n".encode())
            status = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")[0]
            answers = []
            try:
                if b" 200 " in status:
                    context = ssl.create_default_context(cadata=trusting["cert"])
                    await writer.start_tls(context, server_hostname=name or host)
                for request in requests:
                    writer.write(request.replace(b"{port}", b"%d" % port))
                    answers.append(await asyncio.wait_for(response(reader), 5))
            except (OSError, asyncio.IncompleteReadError) as error:
                answers.append(type(error).__name__)
            writer.close()
            return status, answers

        async with server, up:
            await scenario(proxy, ask, heard)

    asyncio.run(main())


async def response(reader) -> bytes:
    status, *lines = (await reader.readuntil(b"\r\n\r\n")).split(b"\r\n")
    size = next(int(line[16:]) for line in lines if line.startswith(b"Content-Length"))
    return status + b"\r\n" + await reader.readexactly(size)


def counts(proxy):
    return {(c["machine"], c["result"]): c["count"] for c in proxy.counts()}


def test_a_listed_host_with_a_secret_sees_the_real_value_on_every_request(pki):
    async def scenario(proxy, ask, heard):
        status, answers = await ask(LISTED, get(KEY), CHUNKED, get(KEY))
        assert status == b"HTTP/1.1 200 Connection established"
        assert all(a.startswith(b"HTTP/1.1 200 OK") for a in answers), answers
        assert len(heard) == 3
        assert all(f"Authorization: Bearer {REAL}\r\n".encode() in h for h in heard)
        assert not any(KEY.encode() in h for h in heard)
        assert heard[1].endswith(b"5\r\nhello\r\n0\r\n\r\n")
        assert counts(proxy) == {("m_a", "substituted"): 1}

    run(pki, scenario)


def test_a_second_listed_host_without_a_secret_is_tunneled_untouched(pki):
    async def scenario(proxy, ask, heard):
        _, refused = await ask(SECOND, get(KEY), trusting=pki[0])
        assert refused == ["SSLCertVerificationError"]
        _, answers = await ask(SECOND, get(KEY), trusting=pki[1])
        assert answers[0].startswith(b"HTTP/1.1 200 OK")
        assert heard == [get(KEY)]
        assert counts(proxy) == {("m_a", "allowed"): 2}

    run(pki, scenario)


def test_an_unlisted_host_is_refused(pki):
    async def scenario(proxy, ask, heard):
        assert (await ask("unlisted.example", get(KEY)))[0] == NO
        assert (heard, counts(proxy)) == ([], {("m_a", "refused"): 1})

    run(pki, scenario)


TWO_LENGTHS = "Content-Length: 1\r\nTransfer-Encoding: chunked\r\n"
AUTH = f"Authorization: Bearer {KEY}\r\n"
EVIL = "attacker.example"
BAD = {
    "a placeholder for another host": get(OTHER_KEY, "X-Api-Key"),
    "two lengths": get(KEY, extra=TWO_LENGTHS),
    "a folded header": get(KEY, extra=" folded\r\n"),
    "another Host": ask_for(f"Host: {EVIL}\r\n{AUTH}"),
    "a second Host": get(KEY, extra=f"Host: {EVIL}\r\n"),
    "no Host": ask_for(AUTH),
    "a Host on another port": ask_for(f"Host: {LISTED}:1\r\n{AUTH}"),
    "a Host with userinfo": ask_for(f"Host: x@{LISTED}\r\n{AUTH}"),
    "a Host with a padded name": ask_for(f"Host: {LISTED}\xa0\r\n{AUTH}"),
    "a Host behind a bare line feed": get(KEY, extra=f"X-A: a\nHost: {EVIL}\r\n"),
    "a Host behind a bare return": get(KEY, extra=f"X-A: a\rHost: {EVIL}\r\n"),
    "a header name with a space": get(KEY, extra=f"Host : {EVIL}\r\n"),
    "an absolute target elsewhere": ask_for(
        f"Host: {LISTED}\r\n{AUTH}", f"GET https://{EVIL}/ HTTP/1.1"),
    "an absolute target with userinfo": ask_for(
        f"Host: {LISTED}\r\n{AUTH}", f"GET https://{LISTED}@{EVIL}/ HTTP/1.1"),
    "an absolute target on another port": ask_for(
        f"Host: {LISTED}\r\n{AUTH}", f"GET https://{LISTED}:1/ HTTP/1.1"),
    "a plain-http absolute target": ask_for(
        f"Host: {LISTED}\r\n{AUTH}", f"GET http://{LISTED}/ HTTP/1.1"),
    "a target with a tab": ask_for(f"Host: {LISTED}\r\n{AUTH}", "GET /\tx HTTP/1.1"),
    "an HTTP/2 preface": b"PRI * HTTP/2.0\r\n\r\n",
    "a CONNECT inside the tunnel": ask_for(
        f"Host: {EVIL}\r\n{AUTH}", f"CONNECT {EVIL}:443 HTTP/1.1"),
}
GOOD = {
    "a Host with its port": ask_for(f"Host: {LISTED}:{{port}}\r\n{AUTH}"),
    "a Host in capitals with a dot": ask_for(f"host:  API.Example. \r\n{AUTH}"),
    "an absolute target for the host": ask_for(
        f"Host: {LISTED}\r\n{AUTH}", f"GET https://{LISTED}:{{port}}/a?b HTTP/1.1"),
}  # fmt: skip


@pytest.mark.parametrize("bad", BAD)
def test_a_request_the_proxy_cannot_vouch_for_is_refused_and_counted(pki, bad):
    async def scenario(proxy, ask, heard):
        _, answers = await ask(LISTED, BAD[bad])
        assert answers[0].startswith(NO), answers
        assert (heard, counts(proxy)) == ([], {("m_a", "refused"): 1})

    run(pki, scenario)


@pytest.mark.parametrize("good", GOOD)
def test_a_request_for_the_authorised_host_is_substituted(pki, good):
    async def scenario(proxy, ask, heard):
        _, answers = await ask(LISTED, GOOD[good])
        assert answers[0].startswith(b"HTTP/1.1 200 OK"), answers
        assert len(heard) == 1 and f"Bearer {REAL}\r\n".encode() in heard[0]
        assert counts(proxy) == {("m_a", "substituted"): 1}

    run(pki, scenario)


def test_every_request_on_a_kept_alive_connection_is_held_to_the_host(pki):
    async def scenario(proxy, ask, heard):
        evil = ask_for(f"Host: {EVIL}\r\n{AUTH}")
        _, answers = await ask(LISTED, get(KEY), evil, get(KEY))
        assert answers[0].startswith(b"HTTP/1.1 200 OK"), answers
        assert answers[1].startswith(NO) and len(answers) == 3, answers
        assert len(heard) == 1 and EVIL.encode() not in heard[0]
        assert counts(proxy) == {("m_a", "substituted"): 1, ("m_a", "refused"): 1}

    run(pki, scenario)


def test_a_hello_for_another_name_gets_no_certificate(pki):
    async def scenario(proxy, ask, heard):
        _, answers = await ask(LISTED, get(KEY), name="elsewhere.example")
        assert answers[0] in ("SSLError", "ConnectionResetError"), answers
        assert (heard, counts(proxy)) == ([], {("m_a", "refused"): 1})

    run(pki, scenario)


def test_a_host_longer_than_a_common_name_is_named_whole_in_its_certificate(
    pki, tmp_path
):
    host = "a" * 40 + "." + "b" * 20 + ".example"
    cert, _ = authority.signed(pki[0], host)
    (tmp_path / "leaf.pem").write_text(cert)
    decoded = ssl._ssl._test_decode_cert(str(tmp_path / "leaf.pem"))
    assert decoded["subjectAltName"] == (("DNS", host),)
    assert all(len(value) <= 64 for ((_, value),) in decoded["subject"])
