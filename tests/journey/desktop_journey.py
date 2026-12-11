"""The agent's desktop journey on hostbox mcp alone, with no model. journey.sh
--desktop runs it with a machine's name and three agent tokens of one owner, in
JOURNEY_OWN, JOURNEY_TWO of scope own too, and JOURNEY_ALL of scope all."""

import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from base64 import b64decode
from contextlib import suppress
from secrets import token_hex

HOME = "/data/home/journey"
# A field over the top half of the page and a button over the bottom half, so a
# click at a fixed point lands whatever the browser's own bars take.
SERVE = r"""import http.server, secrets, urllib.parse
PAGE = b'''<!doctype html><style>body{margin:0}input,button{position:fixed;left:0;
width:100%;height:50vh;font-size:48px}button{top:50vh}p{position:fixed;right:8px}</style>
<input id=f onclick="r('click')"><button onclick="go()">Go</button><p id=l>not yet</p>
<link rel=icon href=data:,><script>function r(e){fetch('/?e='+encodeURIComponent(e))}
function go(){l.textContent='said '+f.value;r('line '+l.textContent)}</script>'''
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url, cookie = urllib.parse.urlsplit(self.path), self.headers['Cookie'] or '-'
        said = urllib.parse.parse_qs(url.query).get('e', ['visit ' + cookie])[0]
        new = said[:5] == 'visit' and 'journey=' not in cookie
        value = 'journey=' + secrets.token_hex(8)
        with open('log', 'a') as log: log.write(said + '\n' + new * f'set {value}\n')
        self.send_response(200)
        if new: self.send_header('Set-Cookie', value + '; Max-Age=86400')
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(PAGE)
server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page)
open('port', 'w').write(str(server.server_port))
server.serve_forever()
"""
STEPS = ("create", "screen", "page", "screenshot", "click", "form", "files", "login",
         "other-own", "other-all", "delete")  # fmt: skip


Skip = type("Skip", (Exception,), {})
Aside = type("Aside", (Skip,), {})  # skips its own step and no other


class Refused(Exception):
    def __init__(self, said: str, answer: dict | None = None):
        super().__init__(said)
        self.answer = answer or {}


class Mcp:
    def __init__(self, token: str):
        env, self.said = os.environ | {"HOSTBOX_TOKEN": token}, tempfile.TemporaryFile()
        host = ["--host", env["HOSTBOX_HOST"]] if env.get("HOSTBOX_HOST") else []
        self.proc = subprocess.Popen(
            ["hostbox", "mcp", *host],
            env=env,
            text=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=self.said,
        )
        hello = {"protocolVersion": "2025-06-18", "capabilities": {}}
        self.ask("initialize", hello | {"clientInfo": {"name": "j", "version": "1"}})
        print(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
              file=self.proc.stdin, flush=True)  # fmt: skip

    def ask(self, method: str, params: dict) -> dict:
        ask = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        print(json.dumps(ask), file=self.proc.stdin, flush=True)
        while line := self.proc.stdout.readline():
            if (message := json.loads(line)).get("id") == 1:
                if "error" in message:
                    raise Refused(f"{method}: {message['error']}")
                return message["result"]
        self.said.seek(0)
        raise Refused(f"hostbox mcp ended: {self.said.read()[-300:].decode()}")

    def tool(self, name: str, /, **arguments):
        result = self.ask("tools/call", {"name": name, "arguments": arguments})
        part = result["content"][0]
        if result.get("isError"):
            with suppress(ValueError):
                raise Refused(f"{name}: {part['text'][:300]}", json.loads(part["text"]))
            raise Refused(f"{name}: {part['text'][:300]}")
        return b64decode(part["data"]) if "data" in part else json.loads(part["text"])


def look(png: bytes) -> tuple[int, int, int]:
    """A PNG's width and height, and how many byte values its filtered rows hold: a
    screen of one colour holds that colour's, its filters', and 0, a dozen at most."""
    at, data, size = 8, b"", (0, 0)
    while png[:8] == b"\x89PNG\r\n\x1a\n" and at < len(png):
        n, chunk = struct.unpack(">I4s", png[at : at + 8])
        body, at = png[at + 8 : at + 8 + n], at + 12 + n
        size = struct.unpack(">II", body[:8]) if chunk == b"IHDR" else size
        data += body if chunk == b"IDAT" else b""
    return *size, len(set(zlib.decompress(data))) if data else 0


class Journey:
    STEPS = STEPS
    DISK = None  # GiB, or the host's default

    def __init__(self, machine: str, clients: dict, record):
        self.machine, self.clients, self.record = machine, clients, record
        self.agent, self.word, self.made = clients["own"], f"hb{token_hex(3)}", None
        self.began = self.size = self.cookie = None

    def on(self, client, name: str, **arguments):
        return client.tool(name, machine=self.machine, **arguments)

    def act(self, client, kind: str, **arguments):
        return self.on(client, "desktop_action", type=kind, **arguments)

    def until(self, client, cmd: str, ok, seconds: float) -> str:
        end = time.monotonic() + seconds
        while not ok(said := self.on(client, "exec", cmd=cmd)["guestOutput"]["stdout"]):
            if time.monotonic() > end:
                raise TimeoutError(f"{cmd} said {said[-200:]!r} after {seconds:.0f} s")
            time.sleep(1)
        return said

    def log(self, client, ok=lambda _: True, seconds=0) -> list[str]:
        return self.until(client, f"cat {HOME}/log", ok, seconds).splitlines()

    def create(self):
        listed = self.agent.tool("list_templates")["templates"]
        if not any(t["id"] == "desktop" and t.get("desktop") for t in listed):
            raise Skip("no desktop template: sudo hostbox template build desktop")
        self.began = time.monotonic()
        try:
            disk = {"persistentDiskGiB": self.DISK} if self.DISK else {}
            made = self.agent.tool("create_machine", name=self.machine,
                                   templateId="desktop", failFast=True,
                                   **disk)  # fmt: skip
        except Refused as refused:
            # One that fails after its operation began made a machine, and one
            # refused before made none: a machine of that name is someone else's.
            if operation := refused.answer.get("operationId"):
                with suppress(Refused):
                    asked = self.agent.tool("get_operation", operation=operation)
                    self.mine(asked["machineId"])
            raise
        self.mine(made.get("machineId", made["id"]))

    def mine(self, machine: str):
        self.made = machine
        self.record(f"made machine:{machine}")

    def screen(self, client=None):
        shown = self.on(client or self.agent, "desktop_start")
        self.size = shown["width"], shown["height"]
        return "{}x{}".format(*self.size)

    def serve(self, client, page: str = SERVE) -> str:
        self.on(client, "write_file", path=f"{HOME}/s.py", content=page, parents=True)
        self.on(client, "exec", cmd=f"rm -f {HOME}/port")  # gone before the job starts
        self.on(client, "start_job", cmd="exec python3 s.py", cwd=HOME)
        return self.until(client, f"cat {HOME}/port", str.strip, 30).strip()

    def page(self, client=None):
        """Serves the page and types its address every 15 s, for up to 10 minutes."""
        client = client or self.agent
        port = self.serve(client)
        visits = sum(x.startswith("visit") for x in self.log(client))
        for _ in range(40):
            self.act(client, "key", keys=["ctrl", "l"])
            self.act(client, "type", text=f"http://127.0.0.1:{port}/")
            self.act(client, "key", keys=["Return"])
            with suppress(TimeoutError):
                seen = self.log(client, lambda out: out.count("visit") > visits, 15)
                return [x for x in seen if x.startswith("visit")][-1]
        raise TimeoutError("the browser never asked for the page")

    def screenshot(self):
        width, height, held = look(self.on(self.agent, "desktop_screenshot"))
        said = f"a {width}x{height} PNG whose rows hold {held} byte values"
        assert (width, height) == self.size and held >= 32, f"{said}, of {self.size}"
        return said

    def press(self, where: float, wanted: str) -> list[str]:
        for _ in range(12):
            x, y = self.size[0] // 2, int(self.size[1] * where)
            self.act(self.agent, "click", x=x, y=y)
            with suppress(TimeoutError):
                return self.log(self.agent, lambda out: wanted in out, 10)
        raise TimeoutError(f"no click reached the page as {wanted!r}")

    def click(self):
        self.press(0.45, "click")
        took = time.monotonic() - self.began
        return f"the first click landed {took:.2f}s after create began"

    def form(self):
        self.act(self.agent, "type", text=self.word)
        line = [x for x in self.press(0.85, "line said") if x.startswith("line ")][-1]
        assert line == f"line said {self.word}", f"the page's line is {line[5:]!r}"
        return f"the page's line reads {line[5:]!r}"

    def files(self):
        nonce = token_hex(4)
        self.on(self.agent, "write_file", path=f"{HOME}/in", content=nonce)
        cmd = f"tr a-z A-Z <{HOME}/in >{HOME}/out && echo {nonce}"
        self.until(self.agent, cmd, lambda out: out == nonce + "\n", 0)
        back = self.on(self.agent, "read_file", path=f"{HOME}/out")["guestOutput"]
        assert back["content"] == nonce.upper(), f"read_file brought back {back}"

    def login(self, client=None):
        """After a stop and a start the browser sends the cookie the page set."""
        client = client or self.agent
        sets = [x[4:] for x in self.log(client) if x.startswith("set ")]
        self.cookie = self.cookie or sets[0]
        self.on(client, "stop_machine")
        self.on(client, "start_machine")
        self.screen(client)
        if self.cookie not in (visit := self.page(client)):
            raise AssertionError(f"the browser lost the login {self.cookie}: {visit}")
        return f"{visit} after a stop and a start"

    def other_own(self):
        try:
            self.clients["two"].tool("get_machine", machine=self.machine)
        except Refused as refused:
            if "not_found" not in str(refused):
                raise
            return "another own token is not_found for it, as the spec says"
        raise AssertionError("another own token reached the machine")

    def other_all(self):
        return self.login(self.clients["all"]) + ", with a token of scope all"

    def delete(self):
        self.agent.tool("delete_machine", machine=self.made, confirm=self.made)
        self.record(f"removed machine:{self.made}")
        self.made = None


def run(machine: str, clients: dict, record=lambda _: None, kind=Journey) -> bool:
    """A line a step, ok, FAILED, or SKIPPED; after a failure only delete runs."""
    journey, why = kind(machine, clients, record), None
    for name in journey.STEPS:
        start, line = time.monotonic(), f"SKIPPED         {name}: {why}"
        try:
            if not why or (name == "delete" and journey.made):
                note = getattr(journey, name.replace("-", "_"))()
                line = f"ok      {time.monotonic() - start:6.2f}s  {name}"
                line += f": {note}" if note else ""
        except Skip as skipped:
            line = f"SKIPPED         {name}: {skipped}"
            why = why or (None if isinstance(skipped, Aside) else str(skipped))
        except Exception as error:
            why, took = why or f"{name} failed", time.monotonic() - start
            line = f"FAILED  {took:6.2f}s  {name}: {type(error).__name__} {error}"[:600]
        print(line, flush=True)
    return why is None


def main(kind=Journey):
    tokens = {s: os.environ[f"JOURNEY_{s.upper()}"] for s in ("own", "two", "all")}
    with open(os.environ.get("JOURNEY_RECORD", os.devnull), "a") as file:
        clients = {scope: Mcp(token) for scope, token in tokens.items()}
        if getattr(kind, "WAITER", False):
            clients["wait"] = Mcp(tokens["own"])
        record = lambda x: print(x, file=file, flush=True)  # noqa: E731
        sys.exit(0 if run(sys.argv[1], clients, record, kind) else 1)


if __name__ == "__main__":
    main()
