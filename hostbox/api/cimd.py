"""Reading a Client ID Metadata Document: the requests hostboxd makes to an
address a stranger names, so each goes only to a public address, the one it
checked, with no credentials, no redirect, and a bound on time and size."""

import asyncio
import ipaddress
import json
import socket
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from urllib.parse import urlsplit, urlunsplit

import httpx

SECONDS, MOST_BYTES, AT_ONCE = 5, 5120, 8
NAT64 = ipaddress.ip_network("64:ff9b::/96")
reading = 0  # fetches in flight
# A lookup cannot be stopped once it runs, so it keeps its place until it ends,
# on threads of its own, and a slow DNS answer holds none of hostboxd's others.
LOOKUPS = ThreadPoolExecutor(AT_ONCE, thread_name_prefix="hostbox-cimd-dns")
looking: set[Future] = set()


class Refused(Exception):
    """Why the document was not read, in words for the consent page."""


def address(url: str) -> bool:
    """https in printable ASCII, with a path and no user, fragment, or dot segment."""
    try:
        parts = urlsplit(url)
        parts.port  # noqa: B018 - a port that is not a number raises here
    except ValueError:
        return False
    return (
        url.isascii() and url.isprintable() and not {" ", "#", "@"} & set(url)
        and parts.scheme == "https" and bool(parts.hostname) and len(url) <= 512
        and parts.path not in ("", "/") and not {".", ".."} & set(parts.path.split("/"))
    )  # fmt: skip


def public(found: str) -> bool:
    """Unicast on the internet, and so is an IPv4 address an IPv6 one carries."""
    ip = ipaddress.ip_address(found.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address):
        inner = ip.ipv4_mapped or ip.sixtofour or (ip.teredo or (None, None))[1]
        if ip in NAT64:
            inner = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if inner is not None and not public(str(inner)):
            return False
    return ip.is_global and not ip.is_multicast


async def resolve(host: str, port: int) -> list[str]:
    looking.difference_update([lookup for lookup in set(looking) if lookup.done()])
    if len(looking) >= AT_ONCE:
        raise Refused(f"this host is looking up {AT_ONCE} other names; try again")
    lookup = LOOKUPS.submit(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    looking.add(lookup)
    return [x[4][0] for x in await asyncio.wrap_future(lookup)]


async def get(found: str, url: str, transport=None) -> tuple[int, dict, bytes]:
    """GET `url` from the address `found`, so no second lookup can move it."""
    parts = urlsplit(url)
    at = f"[{found}]" if ":" in found else found
    at += f":{parts.port}" if parts.port else ""
    sent = {"Host": parts.netloc, "Accept": "application/json",
            "Accept-Encoding": "identity", "User-Agent": "hostbox"}  # fmt: skip
    target = urlunsplit(("https", at, parts.path, parts.query, ""))
    async with (
        httpx.AsyncClient(transport=transport, trust_env=False, timeout=SECONDS) as h,
        h.stream("GET", target, headers=sent,
                 extensions={"sni_hostname": parts.hostname}) as answer,
    ):  # fmt: skip
        if answer.headers.get("content-encoding", "identity") != "identity":
            raise Refused("its document is compressed")
        body = bytearray()
        async for chunk in answer.aiter_raw():
            body += chunk
            if len(body) > MOST_BYTES:
                raise Refused(f"its document is over {MOST_BYTES} bytes")
        return answer.status_code, dict(answer.headers), bytes(body)


async def document(url: str) -> dict:
    """Read at each use and kept nowhere, so a change to it holds at once."""
    global reading
    parts = urlsplit(url)
    if reading >= AT_ONCE:
        raise Refused(f"this host is reading {AT_ONCE} other documents; try again")
    reading += 1
    try:
        async with asyncio.timeout(SECONDS):
            found = await resolve(parts.hostname, parts.port or 443)
            if not found or not all(map(public, found)):
                raise Refused("its address is not a public one")
            status, headers, body = await get(found[0], url)
    except (TimeoutError, OSError, httpx.HTTPError) as error:
        raise Refused(f"it did not answer within {SECONDS} seconds") from error
    finally:
        reading -= 1
    kind = headers.get("content-type", "").split(";")[0].strip() or "no type"
    if status != 200 or kind != "application/json":
        raise Refused(f"it answered {status} {kind}, where hostbox needs 200 "
                      "application/json and follows no redirect")  # fmt: skip
    with suppress(ValueError):
        if isinstance(doc := json.loads(body), dict):
            return doc
    raise Refused("its answer is not a JSON object")
