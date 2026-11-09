import asyncio
import json
import os
import socket
import sys

from .authority import authority
from .proxy import Proxy

SOCKET = "/run/egress.sock"


def serve(proxy: Proxy):
    async def answer(reader, writer) -> None:
        try:
            asked = json.loads(await reader.read())
            said = {"counts": proxy.counts()}
            if "policy" in asked:
                proxy.set_policy(asked["policy"], asked.get("authority"))
                said = {"ok": True}
        except (ValueError, KeyError, TypeError) as why:
            said = {"error": repr(why)}
        writer.write(json.dumps(said).encode())
        await writer.drain()
        writer.close()

    return answer


async def send(path: str, request: bytes) -> bytes:
    reader, writer = await asyncio.open_unix_connection(path)
    writer.write(request)
    writer.write_eof()
    said = await reader.read()
    writer.close()
    return said


async def run(control: int | None = None) -> None:
    """`control` is a listening socket the proxy was handed, in place of its own."""
    proxy = Proxy()
    server = await asyncio.start_server(proxy.handle, "0.0.0.0", 3128)
    if control is None:
        await asyncio.start_unix_server(serve(proxy), SOCKET)
        os.chmod(SOCKET, 0o600)
    else:
        handed = socket.socket(fileno=control)
        await asyncio.start_unix_server(serve(proxy), sock=handed)
    await server.serve_forever()


def main(argv: list[str]) -> int:
    if not argv or argv[0] == "listen":
        asyncio.run(run(int(argv[1]) if argv else None))
    if argv == ["authority"]:
        print(json.dumps(authority()))
        return 0
    given = json.load(sys.stdin) if argv == ["policy"] else None
    asked = {"counts": 1} if given is None else given
    asked = asked if isinstance(asked, dict) else {"policy": asked}
    said = asyncio.run(send(SOCKET, json.dumps(asked).encode())).decode()
    print(said)
    return "error" in json.loads(said)
