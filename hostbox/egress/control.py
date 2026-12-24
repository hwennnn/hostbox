"""Configure the proxy and read counters and logs over a Unix socket."""

import json
import os
import socket
import sys
import threading

SOCKET = "/run/egress.sock"
# hostboxd reads the counts and the log in an exec of its own, which loads only this
# file: the proxy, its authority, and asyncio are loaded where they serve.


def serve(proxy):
    async def answer(reader, writer) -> None:
        try:
            asked = json.loads(await reader.read())
            said = {"counts": proxy.counts()}
            if "policy" in asked:
                proxy.set_policy(asked["policy"], asked.get("authority"))
                said = {"ok": True}
            elif "log" in asked:
                said = {"log": proxy.log(asked["log"])}
        except (ValueError, KeyError, TypeError) as why:
            said = {"error": repr(why)}
        writer.write(json.dumps(said).encode())
        await writer.drain()
        writer.close()

    return answer


def send(path: str, request: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX) as peer:
        peer.connect(path)
        peer.sendall(request)
        peer.shutdown(socket.SHUT_WR)
        return b"".join(iter(lambda: peer.recv(65536), b""))


def taken(proxy, line: bytes) -> bytes:
    """A policy that came on stdin, answered on stdout by its id. What the proxy
    prints the engine logs, so an answer never holds what it was sent."""
    said = {}
    try:
        asked = json.loads(line)
        said["id"] = asked["id"]
        proxy.set_policy(asked["policy"], asked.get("authority"))
        said["ok"] = True
    except (ValueError, KeyError, TypeError) as why:
        said["error"] = type(why).__name__
    return json.dumps(said).encode() + b"\n"


def reading(proxy, loop, given=None, out=None) -> threading.Thread:
    """On Docker hostboxd sends each policy to the running proxy's stdin, through
    the engine's attach, one line each, so no process starts for it. Each line is
    taken whole in the loop's thread, between two connections' steps."""
    given, out = given or sys.stdin.buffer, out or sys.stdout.buffer

    def answer(line: bytes) -> None:
        out.write(taken(proxy, line))
        out.flush()

    def read() -> None:
        for line in given:
            if line.strip():
                loop.call_soon_threadsafe(answer, line)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    return thread


async def answering(proxy, control: int | None):
    """`control` is a listening socket the proxy was handed, in place of its own.
    hostboxd owns its path, in a folder the proxy's uid cannot read."""
    import asyncio

    if control is None:
        server = await asyncio.start_unix_server(serve(proxy), SOCKET)
        os.chmod(SOCKET, 0o600)
        return server
    handed = socket.socket(fileno=control)
    return await asyncio.start_unix_server(
        serve(proxy), sock=handed, cleanup_socket=False
    )


async def run(control: int | None = None) -> None:
    import asyncio

    from .proxy import Proxy

    proxy = Proxy()
    server = await asyncio.start_server(proxy.handle, "0.0.0.0", 3128)
    await answering(proxy, control)
    if control is None:
        reading(proxy, asyncio.get_running_loop())
    await server.serve_forever()


def main(argv: list[str]) -> int:
    if not argv or argv[0] == "listen":
        import asyncio

        asyncio.run(run(int(argv[1]) if argv else None))
    if argv == ["authority"]:
        from .authority import authority

        print(json.dumps(authority()))
        return 0
    given = json.load(sys.stdin) if argv == ["policy"] else None
    asked = {"counts": 1} if given is None else given
    asked = asked if isinstance(asked, dict) else {"policy": asked}
    if len(argv) == 2 and argv[0] == "log":
        asked = {"log": argv[1]}
    said = send(SOCKET, json.dumps(asked).encode()).decode()
    print(said)
    return "error" in json.loads(said)
