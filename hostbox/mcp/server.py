import json
import logging
import sys
from collections.abc import Iterable
from contextlib import suppress
from importlib.metadata import version
from socket import SHUT_RDWR
from threading import Lock, Thread, current_thread
from threading import enumerate as running
from time import monotonic
from typing import BinaryIO

import httpcore
import httpx

from hostbox.client.client import Client, HostboxError, made_here
from hostbox.mcp.tools import Tool, for_scope, next_step, offered

PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PARSE_ERROR, INVALID_REQUEST = -32700, -32600
NO_METHOD, INVALID_PARAMS = -32601, -32602
DRAIN_SECONDS = 10


def tool_result(value: dict, failed: bool) -> dict:
    text = json.dumps(value, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def outcome(client: Client, tools: dict[str, Tool], name: str, arguments: dict) -> dict:
    try:
        return tool_result(tools[name].run(client, arguments), False)
    except HostboxError as error:
        refused = error.error
    except Exception as bug:
        logging.exception(name)
        refused = made_here("internal", f"a bug in hostbox mcp: {bug!r}", False)
    return tool_result(refused | {"next": next_step(name, refused, tools)}, True)


class Server:
    """With no out, handle returns each answer and runs a tool before it returns."""

    def __init__(self, client: Client, tools: dict, out: BinaryIO | None) -> None:
        self.client, self.tools, self.out = client, tools, out
        self.writing = Lock()

    def send(self, id: object, **answer: object) -> dict:
        message = {"jsonrpc": "2.0", "id": id} | answer
        if self.out is not None:
            with self.writing:
                self.out.write(json.dumps(message).encode() + b"\n")
                self.out.flush()
        return message

    def refuse(self, id: object, code: int, message: str) -> dict:
        return self.send(id, error={"code": code, "message": message})

    def initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "hostbox", "version": version("hostbox")},
        }

    def list_tools(self, _: dict) -> dict:
        return {"tools": [tool.listing() for tool in self.tools.values()]}

    def call_tool(self, id: object, params: dict) -> dict | None:
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in self.tools:
            return self.refuse(id, INVALID_PARAMS, f"no tool {name!r}")
        if not isinstance(arguments, dict):
            return self.refuse(id, INVALID_PARAMS, "arguments must be an object")

        def work() -> dict:
            answer = outcome(self.client, self.tools, name, arguments)
            return self.send(id, result=answer)

        if self.out is None:
            return work()
        Thread(target=work, daemon=True).start()
        return None

    def handle(self, message: object) -> dict | None:
        if not isinstance(message, dict):
            return self.refuse(None, INVALID_REQUEST, "send one JSON object per line")
        if "id" not in message:
            return None
        id, method = message["id"], message.get("method")
        params = message.get("params", {})
        if not isinstance(method, str):
            return self.refuse(id, INVALID_REQUEST, "a request needs a method")
        if not isinstance(params, dict):
            return self.refuse(id, INVALID_PARAMS, "params must be an object")
        if method == "tools/call":
            return self.call_tool(id, params)
        methods = {
            "initialize": self.initialize, "tools/list": self.list_tools,
            "ping": lambda _: {},
        }  # fmt: skip
        if method not in methods:
            return self.refuse(id, NO_METHOD, f"no method {method}")
        return self.send(id, result=methods[method](params))

    def serve(self, lines: Iterable[bytes]) -> None:
        for line in lines:
            if not line.strip():
                continue
            try:
                message = json.loads(line)
            except ValueError:
                self.refuse(None, PARSE_ERROR, "a line was not JSON")
                continue
            self.handle(message)
        deadline = monotonic() + DRAIN_SECONDS
        for thread in running():
            if thread is not current_thread():
                thread.join(max(0, deadline - monotonic()))


class Leaving(httpcore.SyncBackend):
    """Keeps the sockets a tool opens, so leave() ends its requests from any thread."""

    def __init__(self) -> None:
        self.sockets, self.left = [], False

    def connect_tcp(self, *args, **kwargs) -> httpcore.NetworkStream:
        if self.left:
            raise httpcore.ConnectError("the caller at /mcp left")
        stream = super().connect_tcp(*args, **kwargs)
        self.sockets.append(stream.get_extra_info("socket"))
        if self.left:
            self.leave()
        return stream

    def leave(self) -> None:
        self.left = True
        for sock in self.sockets:
            with suppress(OSError):
                sock.shutdown(SHUT_RDWR)


def remote(
    url: str, token: str, headers: dict, scope: str, machine: str | None,
    body: bytes, leaves,
):  # fmt: skip
    """One POST at /mcp, run on the caller's own token through hostboxd's routes, with
    headers on each. What it adds to leaves ends the tool's requests in flight."""
    leaving, sent = Leaving(), httpx.HTTPTransport()
    sent._pool = httpcore.ConnectionPool(network_backend=leaving)
    leaves.add(leaving.leave)
    client = Client(url, token, sent, headers)
    server = Server(client, for_scope(scope, machine), None)
    try:
        return server.handle(json.loads(body))
    except ValueError:
        return server.refuse(None, PARSE_ERROR, "the body was not JSON")
    finally:
        client.close()


def run(client: Client, args) -> int:
    tools = offered(args.machine, args.admin)
    Server(client, tools, sys.stdout.buffer).serve(sys.stdin.buffer)
    return 0
