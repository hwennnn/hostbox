"""Dispatch tool calls and serve the embedded desktop view."""

import json
import logging
import secrets
import sys
from base64 import b64decode, b64encode
from collections.abc import Iterable
from contextlib import suppress
from functools import cache
from importlib.metadata import version
from pathlib import Path
from socket import SHUT_RDWR
from threading import Lock, Thread
from threading import enumerate as running
from time import monotonic
from typing import BinaryIO

import httpcore
import httpx

from hostbox.client.client import Client, HostboxError, made_here
from hostbox.mcp.tools import Tool, for_scope, next_step, offered

MODERN = ("2026-07-28",)
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
PROTOCOLS = MODERN + LEGACY
PARSE_ERROR, INVALID_REQUEST = -32700, -32600
NO_METHOD, INVALID_PARAMS = -32601, -32602
HEADER_MISMATCH, UNSUPPORTED_VERSION, NO_RESOURCE = -32020, -32022, -32002
VERSION, CAPABILITIES, SERVER_INFO = (
    f"io.modelcontextprotocol/{key}"
    for key in ("protocolVersion", "clientCapabilities", "serverInfo")
)
PNG = "image/png"
UNICODE = {"ensure_ascii": False}
NAMED = {"tools/call": "name", "resources/read": "uri", "prompts/get": "name"}
DRAIN_SECONDS = 10
CALL = "hostbox-mcp-call"
UI, PAGE = "io.modelcontextprotocol/ui", "text/html;profile=mcp-app"
VIEW = {"uri": "ui://hostbox/screen", "name": "screen", "mimeType": PAGE}
VIEWED = ("desktop_start", "desktop_view")


def asks_for_the_view(capabilities: object) -> bool:
    """The client speaks MCP Apps, as its capabilities say."""
    try:
        return PAGE in capabilities["extensions"][UI]["mimeTypes"]
    except (KeyError, TypeError):
        return False


@cache
def page() -> str:
    here = Path(__file__).parent
    script = (here / "screen.js").read_text()
    return (here / "screen.html").read_text().replace("/*SCRIPT*/", script)


def tool_result(value: dict | bytes | tuple[bytes, dict], failed: bool) -> dict:
    """An image, a JSON text, or an image and the JSON text that goes with it."""
    png, said = value if isinstance(value, tuple) else (None, value)
    if isinstance(said, bytes):
        png, said = said, None
    image = png and {"type": "image", "data": b64encode(png).decode(), "mimeType": PNG}
    text = said is not None and {"type": "text", "text": json.dumps(said, **UNICODE)}
    return {"content": [part for part in (image, text) if part], "isError": failed}


def outcome(client: Client, tools: dict[str, Tool], name: str, arguments: dict) -> dict:
    try:
        return tool_result(tools[name].run(client, arguments), False)
    except HostboxError as error:
        refused = error.error
    except Exception:
        logging.exception(name)
        refused = made_here("internal", "a bug in hostbox mcp; see its log", False)
    return tool_result(refused | {"next": next_step(name, refused, tools)}, True)


def named(header: str | None) -> str | None:
    """Mcp-Name as the client meant it, with its base64 form undone."""
    if header is None or not (header.startswith("=?base64?") and header.endswith("?=")):
        return header
    try:
        return b64decode(header[9:-2], validate=True).decode()
    except ValueError:  # binascii.Error, a non-ASCII header, or bytes not UTF-8
        return None


class Server:
    """With no out, handle returns each answer and runs a tool before it returns.
    Mirrored is the HTTP request's headers, lowercased, and None on stdio."""

    def __init__(self, client: Client, tools, out: BinaryIO | None, mirrored=None):
        self.client, self.tools, self.out = client, tools, out
        self.mirrored, self.status, self.failing = mirrored, 200, 200
        self.ui = self.asked = False
        self.writing = Lock()
        self.info = {"name": "hostbox", "version": version("hostbox")}

    def send(self, id: object, **answer: object) -> dict:
        message = {"jsonrpc": "2.0", "id": id} | answer
        if self.out is not None:
            with self.writing:
                self.out.write(json.dumps(message).encode() + b"\n")
                self.out.flush()
        return message

    def refuse(self, id, code: int, message: str, status=None, data=None) -> dict:
        self.status = self.failing if status is None else status
        error = {"code": code, "message": message}
        return self.send(id, error=error | ({} if data is None else {"data": data}))

    def initialize(self, params: dict) -> dict:
        asked = params.get("protocolVersion")
        if self.mirrored is None:  # Over HTTP no later request is known to be its.
            self.ui = self.asked = asks_for_the_view(params.get("capabilities"))
        return {
            "protocolVersion": asked if asked in LEGACY else LEGACY[0],
            "capabilities": self.capabilities(),
            "serverInfo": self.info,
        }

    def capabilities(self) -> dict:
        if not self.ui:
            return {"tools": {}}
        return {"tools": {}, "resources": {}, "extensions": {UI: {}}}

    def views(self) -> dict:
        """The screen as an MCP App, only for a client that asked for it."""
        if not self.ui:
            return {}
        shown = VIEW | {"text": page(), "_meta": {"ui": {"prefersBorder": True}}}
        listed, read = {"resources": [VIEW]}, {"contents": [shown]}
        return {"resources/list": lambda _: listed, "resources/read": lambda _: read}

    def no_view(self, id: object, method: str, params: dict) -> dict | None:
        uri = params.get("uri")
        if method != "resources/read" or uri == VIEW["uri"]:
            return None
        return self.refuse(id, NO_RESOURCE, f"no resource {uri!r}", data={"uri": uri})

    def complete(self, result: dict) -> dict:
        return result | {"resultType": "complete", "_meta": {SERVER_INFO: self.info}}

    def discover(self, _: dict) -> dict:
        speaks = list(PROTOCOLS)
        return {"supportedVersions": speaks, "capabilities": self.capabilities()}

    def list_tools(self, _: dict) -> dict:
        linked = {"_meta": {"ui": {"resourceUri": VIEW["uri"]}}} if self.ui else {}
        return {"tools": [
            tool.listing() | (linked if tool.name in VIEWED else {})
            for tool in self.tools.values()
        ]}  # fmt: skip

    def call_tool(self, id: object, params: dict, shape=dict) -> dict | None:
        name, arguments = params.get("name"), params.get("arguments", {})
        if not isinstance(name, str) or name not in self.tools:
            return self.refuse(id, INVALID_PARAMS, f"no tool {name!r}")
        if not isinstance(arguments, dict):
            return self.refuse(id, INVALID_PARAMS, "arguments must be an object")

        def work() -> dict:
            answer = outcome(self.client, self.tools, name, arguments)
            return self.send(id, result=shape(answer))

        if self.out is None:
            return work()
        Thread(target=work, daemon=True, name=CALL).start()
        return None

    def handle(self, message: object) -> dict | None:
        if not isinstance(message, dict):
            return self.refuse(None, INVALID_REQUEST, "send one JSON object per line")
        if "id" not in message:
            return None
        id, method = message["id"], message.get("method")
        params = message.get("params", {})
        meta = params.get("_meta") if isinstance(params, dict) else None
        said = meta.get(VERSION) if isinstance(meta, dict) else None
        header = (self.mirrored or {}).get("mcp-protocol-version")
        modern = header in MODERN or said is not None and said not in LEGACY
        self.failing = 400 if modern else 200
        if not isinstance(method, str):
            return self.refuse(id, INVALID_REQUEST, "a request needs a method")
        if not isinstance(params, dict):
            return self.refuse(id, INVALID_PARAMS, "params must be an object")
        if said is None and header in MODERN:
            return self.missing(id, VERSION)
        if modern:
            return self.modern(id, method, params, said)
        if header is not None and header not in PROTOCOLS:
            return self.unsupported(id, header)
        if said is not None and header is not None and header != said:
            wrong = f"Header mismatch: MCP-Protocol-Version {header!r} is not {said!r}"
            return self.refuse(id, HEADER_MISMATCH, wrong, 400)
        return self.legacy(id, method, params)

    def missing(self, id: object, key: str) -> dict:
        return self.refuse(id, INVALID_PARAMS, f"no {key} in params._meta", 400)

    def unsupported(self, id: object, asked: object) -> dict:
        said = {"supported": list(PROTOCOLS), "requested": asked}
        refusal = "Unsupported protocol version"
        return self.refuse(id, UNSUPPORTED_VERSION, refusal, 400, said)

    def mismatch(self, method: str, params: dict, said: str) -> str | None:
        """What in the HTTP headers disagrees with the body, if anything does."""
        if self.mirrored is None:
            return None
        sent = {"MCP-Protocol-Version": said, "Mcp-Method": method}
        if method in NAMED:
            sent["Mcp-Name"] = params.get(NAMED[method])
        for header, body in sent.items():
            value = self.mirrored.get(header.lower())
            value = named(value) if header == "Mcp-Name" else value
            if value is None or value != body:
                return f"Header mismatch: {header} {value!r} is not the body's {body!r}"
        return None

    def modern(self, id: object, method: str, params: dict, said) -> dict | None:
        """A request of 2026-07-28: stateless, its version and capabilities in _meta."""
        wrong = self.mismatch(method, params, said)
        if wrong is not None:
            return self.refuse(id, HEADER_MISMATCH, wrong, 400)
        if said not in MODERN:
            return self.unsupported(id, said)
        if not isinstance(params["_meta"].get(CAPABILITIES), dict):
            return self.missing(id, CAPABILITIES)
        self.ui = asks_for_the_view(params["_meta"][CAPABILITIES])
        if method == "tools/call":
            return self.call_tool(id, params, self.complete)
        methods = {"server/discover": self.discover, "tools/list": self.list_tools}
        methods |= self.views()
        if method not in methods:
            return self.refuse(id, NO_METHOD, f"no method {method} in {said}", 404)
        if missing := self.no_view(id, method, params):
            return missing
        result = methods[method](params) | {"ttlMs": 0, "cacheScope": "private"}
        return self.send(id, result=self.complete(result))

    def legacy(self, id: object, method: str, params: dict) -> dict | None:
        """A request of a revision that begins with initialize, as it says."""
        self.ui = self.asked
        if method == "tools/call":
            return self.call_tool(id, params)
        methods = {
            "initialize": self.initialize, "tools/list": self.list_tools,
            "ping": lambda _: {},
        } | self.views()  # fmt: skip
        if method not in methods:
            return self.refuse(id, NO_METHOD, f"no method {method}")
        if missing := self.no_view(id, method, params):
            return missing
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
            if thread.name == CALL:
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
    mirrored: dict, body: bytes, leaves,
) -> tuple[dict | None, int]:  # fmt: skip
    """One POST at /mcp, run on the caller's own token through hostboxd's routes, with
    headers on each, and mirrored the request's MCP headers. What it adds to leaves
    ends the tool's requests in flight. It returns the answer and its HTTP status."""
    leaving, sent = Leaving(), httpx.HTTPTransport()
    sent._pool = httpcore.ConnectionPool(network_backend=leaving)
    leaves.add(leaving.leave)
    client = Client(url, token, sent, headers)
    server = Server(client, for_scope(scope, machine), None, mirrored)
    try:
        answer = server.handle(json.loads(body))
    except ValueError:
        answer = server.refuse(None, PARSE_ERROR, "the body was not JSON")
    finally:
        client.close()
    unread = answer is not None and "error" in answer and answer["id"] is None
    return answer, 400 if unread else server.status


WIDER = (
    "this token reaches more than machine {0}, so hostbox mcp --machine will not "
    "hold it; run `hostbox connect --machine {0}` to save a token for {0} alone"
)


def confine(client: Client, machine: str) -> None:
    """Hold only a token of scope machine on this machine, or refuse to start."""
    if (client.token or "").startswith("hbo_"):
        asked = {"scope": "machine", "machineId": machine}
        name = f"mcp-{secrets.token_hex(5)}"
        client.use(client.create_token({"name": name} | asked)["token"])
        return
    said = made_here("permission_denied", WIDER.format(machine), False)
    refusal = HostboxError(said, 403)
    try:
        client.request("GET", "/v1/machines", params={"limit": 1})
    except HostboxError as error:
        if error.code != "permission_denied":
            raise
    else:
        raise refusal
    try:
        client.machine(machine)
    except HostboxError as error:
        if error.code != "not_found":
            raise
        raise refusal from None


def run(client: Client, args) -> int:
    tools = offered(args.machine, args.admin)
    if args.machine is not None:
        confine(client, args.machine)
    Server(client, tools, sys.stdout.buffer).serve(sys.stdin.buffer)
    return 0
