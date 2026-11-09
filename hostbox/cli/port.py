import asyncio
import sys
from argparse import ArgumentTypeError
from contextlib import suppress

from websockets.exceptions import WebSocketException

from hostbox.cli.commands import show
from hostbox.cli.terminal import inert
from hostbox.client.client import Client, HostboxError
from hostbox.client.ports import carry


def number(text: str, low: int = 1) -> int:
    if text.isdecimal() and low <= int(text) <= 65535:
        return int(text)
    raise ArgumentTypeError(f"{text!r} is not a port from {low} to 65535")


def listen(text: str) -> tuple[str, int]:
    host, _, port = text.rpartition(":")
    return host or "127.0.0.1", number(port, 0)


async def serve(client: Client, args, host: str, port: int) -> None:
    async def carried(reader, writer) -> None:
        try:
            await carry(client, args.machine, args.port, reader, writer)
        except (HostboxError, OSError, WebSocketException) as error:
            print(inert(f"hostbox: a connection ended: {error}"), file=sys.stderr)

    server = await asyncio.start_server(carried, host, port)
    bound = "{}:{}".format(*server.sockets[0].getsockname()[:2])
    said = f"Port {args.port} of {args.machine} is at {bound}. Ctrl-C ends it."
    show(args, {"machine": args.machine, "port": args.port, "listen": bound}, said)
    sys.stdout.flush()
    await server.serve_forever()


def run(client: Client, args) -> None:
    client.access(args.machine, args.port)
    host, port = args.listen or ("127.0.0.1", args.port)
    with suppress(KeyboardInterrupt):
        asyncio.run(serve(client, args, host, port))
