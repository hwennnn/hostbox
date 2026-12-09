import asyncio
import json
import logging
import ssl
from contextlib import suppress

import pytest

from hostbox.egress import authority
from hostbox.egress import proxy as proxy_module
from hostbox.egress.proxy import Proxy, Secret, misaimed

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


def run(pki, scenario, policy=(ENTRY,), dialed=None):
    """A proxy on loopback, where 127.0.0.1 stands in for a public address, and
    an upstream that answers each request with the head it received."""
    ours, theirs = pki
    dialed = [] if dialed is None else dialed

    async def connect(*where):
        dialed.append(where)
        return await asyncio.open_connection(*where)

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

        proxy = Proxy(port, resolve, lambda ip: False, connect, trust)
        proxy.set_policy(list(policy), ours)
        server = await asyncio.start_server(proxy.handle, LOOP, 0)

        async def ask(host, *requests, trusting=ours, name=None, fields=""):
            """CONNECT, then TLS that trusts one authority, then each request."""
            where = server.sockets[0].getsockname()
            reader, writer = await asyncio.open_connection(*where)
            writer.write(f"CONNECT {host}:{port} HTTP/1.1\r\n{fields}\r\n".encode())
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


def test_a_placeholder_tunneled_to_a_listed_host_no_secret_names_is_unseen(pki):
    """The proxy opens no TLS for a host no selected secret names, so a placeholder
    inside that tunnel reaches the host whole, and the connection counts allowed."""
    sent = [ask_for(f"Host: {SECOND}\r\nAuthorization: Bearer {KEY}\r\n"),
            ask_for(f"Host: {SECOND}\r\nX-Api-Key: {OTHER_KEY}\r\n")]  # fmt: skip

    async def scenario(proxy, ask, heard):
        _, answers = await ask(SECOND, *sent, trusting=pki[1])
        assert all(a.startswith(b"HTTP/1.1 200 OK") for a in answers), answers
        assert heard == sent
        assert counts(proxy) == {("m_a", "allowed"): 1}

    run(pki, scenario)


def test_a_placeholder_in_a_body_is_not_read(pki):
    """The proxy checks a request's head alone, so another secret's placeholder in a
    body reaches the host whole, where the same placeholder in a header is refused."""
    body = OTHER_KEY.encode()
    sent = CHUNKED.replace(b"5\r\nhello", b"%x\r\n" % len(body) + body)

    async def scenario(proxy, ask, heard):
        _, answers = await ask(LISTED, sent)
        assert answers[0].startswith(b"HTTP/1.1 200 OK"), answers
        assert len(heard) == 1 and body in heard[0] and REAL.encode() in heard[0]
        assert counts(proxy) == {("m_a", "substituted"): 1}

    run(pki, scenario)


IN_CONNECT = {
    "a host the secret does not name": (SECOND, f"Proxy-Authorization: {KEY}\r\n"),
    "the other secret's host": (OTHER, f"Proxy-Authorization: Bearer {KEY}\r\n"),
    "a second placeholder, for another host": (LISTED, f"X-A: {KEY}{OTHER_KEY}\r\n"),
}  # fmt: skip


@pytest.mark.parametrize("case", IN_CONNECT)
def test_a_placeholder_in_a_connect_head_for_another_host_is_refused(pki, case):
    """No resolve, no dial, no leaf: the proxy refuses before anything goes out."""
    host, fields = IN_CONNECT[case]
    dialed = []

    async def scenario(proxy, ask, heard):
        status, _ = await ask(host, get(KEY), fields=fields)
        assert status == NO
        assert (heard, dialed, proxy.leaves) == ([], [], {})
        assert counts(proxy) == {("m_a", "refused"): 1}
        status, answers = await ask(host, ask_for(f"Host: {host}\r\n"),
                                    trusting=pki[host == SECOND], fields="X-A: b\r\n")
        assert status.endswith(b" 200 Connection established"), answers
        assert answers[0].startswith(b"HTTP/1.1 200 OK"), answers

    run(pki, scenario, dialed=dialed)


def test_a_placeholder_in_a_connect_head_for_its_host_goes_nowhere(pki):
    """The CONNECT head is the proxy's alone: neither the placeholder in it nor the
    real value reaches the host, and only a request inside the TLS is swapped."""
    plain = ask_for(f"Host: {LISTED}\r\n")

    async def scenario(proxy, ask, heard):
        fields = f"Proxy-Authorization: Bearer {KEY}\r\n"
        _, answers = await ask(LISTED, plain, fields=fields)
        assert answers[0].startswith(b"HTTP/1.1 200 OK"), answers
        assert heard == [plain]
        assert counts(proxy) == {("m_a", "allowed"): 1}

    run(pki, scenario)


def test_another_machines_placeholder_in_a_connect_head_is_not_matched(pki):
    """A guest's refusals answer only for its own placeholders, so it cannot learn
    whether a string is another machine's."""
    theirs = dict(ENTRY, machine="m_b", local="10.201.0.2", peer="10.201.0.3")
    ours = dict(ENTRY, secrets=[])

    async def scenario(proxy, ask, heard):
        fields = f"Proxy-Authorization: Bearer {KEY}\r\nX-B: {OTHER_KEY}\r\n"
        status, answers = await ask(SECOND, get(KEY), trusting=pki[1], fields=fields)
        assert status.endswith(b" 200 Connection established")
        assert heard == [get(KEY)]
        assert counts(proxy) == {("m_a", "allowed"): 1}

    run(pki, scenario, policy=(ours, theirs))


def test_a_connect_head_past_64_kib_is_refused_unread(pki):
    dialed = []

    async def scenario(proxy, ask, heard):
        with pytest.raises((asyncio.IncompleteReadError, ConnectionResetError)):
            await ask(SECOND, fields=f"X-A: {KEY}{'a' * 65536}\r\n")
        assert (heard, dialed) == ([], [])
        assert counts(proxy) == {("m_a", "refused"): 1}

    run(pki, scenario, dialed=dialed)


class Unread(str):
    def __contains__(self, _):
        raise AssertionError("the head was scanned")


def test_a_machine_with_no_secret_never_scans_a_connect_head():
    head = Unread(f"CONNECT {LISTED}:443 HTTP/1.1\r\nX-A: {KEY}\r\n\r\n")
    assert misaimed(head, SECOND, ()) is False
    with pytest.raises(AssertionError, match="scanned"):
        misaimed(head, SECOND, (Secret(KEY, frozenset([LISTED]), "x", REAL),))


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


def test_nothing_the_proxy_says_holds_the_value_or_the_placeholder(pki, caplog, capfd):
    async def scenario(proxy, ask, heard):
        await ask(LISTED, get(KEY), get(KEY, "X-Api-Key"))
        await ask(OTHER, get(KEY, "X-Api-Key"))
        assert any(REAL.encode() in h for h in heard)

    caplog.set_level(logging.DEBUG)
    run(pki, scenario)
    said = caplog.text + "".join(capfd.readouterr())
    assert REAL not in said and "other-real" not in said and KEY not in said


def test_a_leaf_stays_only_while_a_secret_names_its_host(pki):
    """A machine that keeps a secret keeps the authority in the policy: a leaf for a
    host none of its secrets names any more is not kept, so the next secret for it
    gets a new one, as attack 22 needs to stop a signing openssl."""
    proxy = Proxy()
    proxy.set_policy([ENTRY], pki[0])
    for host in (LISTED, OTHER):
        asyncio.run(proxy.leaf("m_a", host))
    kept = dict(ENTRY, secrets=SECRETS[1:])
    proxy.set_policy([kept, dict(ENTRY, machine="m_b", peer="10.0.0.3")], pki[0])
    assert set(proxy.leaves) == {("m_a", OTHER)}


def test_a_new_machine_has_the_proxy_sign_though_another_holds_its_hosts_leaves(
    pki, monkeypatch
):
    """Attack 22 stops the openssl that signs a leaf for its own new machine, so a
    machine whose secrets name the same hosts for the whole run cannot stop it."""
    signed = []

    def signing(ca, host):
        signed.append(host)
        return authority.server_context(ca, host)

    monkeypatch.setattr(proxy_module, "server_context", signing)
    keep = dict(ENTRY, machine="m_keep")
    mine = dict(ENTRY, machine="m_signer", secrets=SECRETS[:1])

    async def scenario(proxy, ask, heard):
        for host in (LISTED, OTHER):
            assert (await ask(host, get(KEY)))[0].endswith(b"established")
        proxy.set_policy([dict(keep, peer="10.0.0.3"), mine], pki[0])
        status, answers = await ask(LISTED, get(KEY))
        assert answers[0].startswith(b"HTTP/1.1 200 OK"), answers
        assert signed == [LISTED, OTHER, LISTED]
        proxy.set_policy([dict(keep, peer="10.0.0.3")], pki[0])
        assert len(proxy.leaves) == 2

    run(pki, scenario, policy=(keep,))


def test_a_substituted_connection_logs_what_the_guest_sent_and_no_secret(pki):
    async def scenario(proxy, ask, heard):
        _, answers = await ask(LISTED, get(KEY), CHUNKED)
        [row], kept = proxy.log("m_a")["connections"], json.dumps(proxy.log("m_a"))
        assert (row["host"], row["result"], len(answers)) == (LISTED, "substituted", 2)
        assert row["bytesOut"] == len(get(KEY)) + len(CHUNKED)
        head = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n"
        assert row["bytesIn"] == sum(len(head % len(h)) + len(h) for h in heard)
        assert REAL not in kept and KEY not in kept

    run(pki, scenario)
