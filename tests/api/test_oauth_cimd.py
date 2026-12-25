"""Signing in by a Client ID Metadata Document, with no network: stand-ins resolve."""

import asyncio
import ipaddress
import json
from urllib.parse import urlsplit

import httpx
import pytest
from test_oauth import CALLBACK, Connector, granted, oauth_error

from hostbox.api import cimd

URL = "https://client.example/oauth/client.json"
PUBLIC = "93.184.215.14"
CGNAT = str(ipaddress.IPv4Address(0x64400001))  # in 100.64/10, kept out of the text


@pytest.fixture
def web(monkeypatch):
    seen = {"resolved": [], "fetched": [], "docs": {URL: document()}}

    async def resolve(host, port):
        seen["resolved"].append(host)
        return seen.get("addresses", [PUBLIC])

    async def get(address, url):
        seen["fetched"].append((address, url))
        found = seen["docs"][url]
        return found() if callable(found) else found

    monkeypatch.setattr(cimd, "resolve", resolve)
    monkeypatch.setattr(cimd, "get", get)
    return seen


def document(url=URL, headers=None, **changed):
    body = {"client_id": url, "client_name": "Hosted agent",
            "redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none"}
    body |= changed  # fmt: skip
    sent = {"content-type": "application/json"} | (headers or {})
    return 200, sent, json.dumps(body).encode()


def cimd_client(fake, url=URL):
    client = Connector(fake.server.url, "hbo_t")
    client.client_id = url
    return client


def test_a_client_document_signs_in_and_the_page_names_its_host(fake, web):
    client = cimd_client(fake)
    assert client.discover()["client_id_metadata_document_supported"] is True
    page = client.page()
    assert page.status_code == 200, page.text
    assert "client.example" in page.text and "Hosted agent" in page.text
    assert web["fetched"] == [(PUBLIC, URL)] and web["resolved"] == ["client.example"]
    code = client.code()
    other = client.exchange(code, client_id="https://other.example/client.json")
    assert oauth_error(other) == (400, "invalid_grant")
    access, refresh = granted(client.exchange(client.code()))
    (token,) = [x for x in client.tokens() if x["name"].startswith("oauth-")]
    assert token["name"].startswith("oauth-hosted-agent-")
    granted(client.refresh(refresh))
    assert client.tools(access).status_code == 401


@pytest.mark.parametrize("addresses", [
    ["127.0.0.1"], ["10.1.2.3"], ["172.16.0.9"], ["192.168.1.1"], [CGNAT],
    ["169.254.169.254"], ["224.0.0.251"], ["0.0.0.0"], ["255.255.255.255"],
    ["::1"], ["fe80::1"], ["fc00::1"], ["fd00:ec2::254"], ["ff0e::1"], ["::"],
    ["::ffff:127.0.0.1"], ["::ffff:169.254.169.254"], ["64:ff9b::a9fe:a9fe"],
    ["2002:7f00:1::1"], ["2001:0:4136:e378:8000:63bf:80ff:fffe"],
    [PUBLIC, "10.0.0.1"], [],
])  # fmt: skip
def test_a_document_on_a_private_address_is_never_fetched(fake, web, addresses):
    web["addresses"] = addresses
    page = cimd_client(fake).page()
    assert page.status_code == 400 and "location" not in page.headers
    assert "public" in page.text and web["fetched"] == []


@pytest.mark.parametrize("url", [
    "http://a.example/c.json", "https://a.example", "https://a.example/",
    "https://a.example/a/../c.json", "https://a.example/./c.json", "https:///c.json",
    "https://u:p@a.example/c.json", "https://a.example/c.json#x", "https://ä.example/c",
    "https://a.example:99999/c.json", "https://a.example/" + "a" * 520,
    "https://a.example/c\n.json", "https://a.example/c .json",
])  # fmt: skip
def test_a_client_id_that_is_not_a_document_address_fetches_nothing(fake, web, url):
    page = cimd_client(fake, url).page()
    assert page.status_code == 400 and "location" not in page.headers
    assert web["fetched"] == [] and web["resolved"] == []


def slow():
    raise TimeoutError


@pytest.mark.parametrize("answer", [
    document(client_id="https://client.example/other.json"),
    document(redirect_uris=["https://elsewhere.example/cb"]),
    document(redirect_uris=["http://elsewhere.example/cb"]), document(redirect_uris=[]),
    document(token_endpoint_auth_method="client_secret_basic"),
    document(client_name="x" * 65), document(headers={"content-type": "text/html"}),
    (302, {"location": "https://elsewhere.example/c.json"}, b""),
    (200, {"content-type": "application/json"}, b"[1]"),
    (200, {"content-type": "application/json"}, b"{not json"), slow,
])  # fmt: skip
def test_a_document_that_does_not_vouch_for_the_redirect_stops_it(fake, web, answer):
    web["docs"][URL] = answer
    page = cimd_client(fake).page()
    assert page.status_code == 400 and "location" not in page.headers
    assert "client.example" in page.text


def test_a_document_is_read_again_at_each_use_whatever_its_headers(fake, web):
    client = cimd_client(fake)
    web["docs"][URL] = document(headers={"cache-control": "max-age=3600"})
    assert client.page().status_code == 200
    web["docs"][URL] = document(redirect_uris=["https://elsewhere.example/cb"])
    assert client.page().status_code == 400 and len(web["fetched"]) == 2


def streamed(body, **headers):
    sent = {name.replace("_", "-"): value for name, value in headers.items()}
    return httpx.Response(200, headers=sent, stream=httpx.ByteStream(body))


def test_the_fetch_connects_to_the_address_it_checked_with_no_credentials():
    seen = []

    def answer(request):
        seen.append(request)
        return streamed(b"{}")

    status, _, body = asyncio.run(cimd.get(
        PUBLIC, URL + "?v=1", transport=httpx.MockTransport(answer)))
    (request,) = seen
    assert (status, body) == (200, b"{}")
    assert request.url.host == PUBLIC and request.url.path == "/oauth/client.json"
    assert request.url.query == b"v=1" and request.url.scheme == "https"
    assert request.headers["host"] == "client.example"
    assert request.extensions["sni_hostname"] == "client.example"
    assert not {"cookie", "authorization"} & set(request.headers)
    for refused in (streamed(b"x" * 10**6), streamed(b"{}", content_encoding="gzip")):
        with pytest.raises(cimd.Refused):
            sent = httpx.MockTransport(lambda r, refused=refused: refused)
            asyncio.run(cimd.get(PUBLIC, URL, transport=sent))
    six = asyncio.run(cimd.get("2606:2800::1", URL, transport=httpx.MockTransport(
        lambda r: streamed(urlsplit(str(r.url)).netloc.encode()))))
    assert six[2] == b"[2606:2800::1]"


def test_a_lookup_past_its_time_keeps_its_place_until_it_ends(monkeypatch):
    # Review: a lookup cut off at 5 s gave back its place while its thread still
    # ran, so slow DNS answers could pile up without bound.
    import threading

    let_go = threading.Event()

    def slow(host, port, *_, **__):
        let_go.wait(10)
        return [(0, 0, 0, "", ("93.184.215.14", port))]

    monkeypatch.setattr(cimd.socket, "getaddrinfo", slow)
    monkeypatch.setattr(cimd, "SECONDS", 0.05)
    monkeypatch.setattr(cimd, "looking", set())
    read = asyncio.run
    try:
        for _ in range(cimd.AT_ONCE):
            with pytest.raises(cimd.Refused, match="did not answer"):
                read(cimd.document("https://slow.example/client.json"))
        with pytest.raises(cimd.Refused, match="looking up"):
            read(cimd.document("https://slow.example/client.json"))
    finally:
        let_go.set()
    for lookup in list(cimd.looking):
        lookup.result(5)
    assert read(cimd.resolve("slow.example", 443)) == ["93.184.215.14"]
