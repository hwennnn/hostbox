import os
import re
import socket
import subprocess
import sys
from time import monotonic, sleep

import httpx
import pytest

from hostbox.client.client import Client
from hostbox.host.units import REFUSED

LAUNCH = r"""
import logging
from pathlib import Path
from hostbox import durable
import hostbox.daemon as daemon
from hostbox.cli.main import main
made = daemon.create_app
def create_app(*given, **named):
    logging.info("a line from the root logger")
    logging.getLogger("hostbox.said").info("a line from a module logger")
    durable.unreadable(Path("torn.json"), "cut short")
    said = logging.getLogger("hostbox.said")
    said.debug("a debug line from hostbox")
    said.warning("machine %s", "m\n<6>INFO forged: by a name\r\x1b")
    try:
        raise ValueError("first line\n<6>INFO forged: by a guest")
    except ValueError:
        logging.exception("holder pass failed")
    return made(*given, **named)
daemon.create_app = create_app
raise SystemExit(main(["up", "--runtime", "fake"]))
"""
ACCESS = r'^INFO: +127\.0\.0\.1:\d+ - "POST /mcp HTTP/1\.1" {}'
ESCAPED = r"machine m\n<6>INFO forged: by a name\r\x1b"
SECRET = "sk-the-real-value-" + "9" * 24


def started(home, journal=False, **env):
    """hostboxd as its unit starts it, `hostbox up`, with what it writes in files,
    and with stderr as the journal's stream where `journal` says so."""
    out, err = home / "stdout", home / "stderr"
    written = os.fstat((errors := err.open("w")).fileno())
    env |= {"JOURNAL_STREAM": f"{written.st_dev}:{written.st_ino}"} if journal else {}
    process = subprocess.Popen(
        [sys.executable, "-c", LAUNCH], stdout=out.open("w"), stderr=errors, cwd=home,
        env={"HOME": str(home), "PATH": os.environ["PATH"], "HOSTBOX_PORT": "0", **env},
    )  # fmt: skip
    deadline = monotonic() + 30
    while not (found := re.search(r"running on (\S+)", err.read_text())):
        assert process.poll() is None and monotonic() < deadline, err.read_text()
        sleep(0.05)
    owner = (home / ".hostbox/token").read_text()
    return process, Client(found.group(1), owner), out, err


def stopped(process, out, err):
    process.terminate()
    process.wait(10)
    return out.read_text(), err.read_text()


def mcp(client, token):
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    sent = {"Authorization": f"Bearer {token}", "Host": client.url[7:]}
    return httpx.post(f"{client.url}/mcp", json=body, headers=sent, timeout=30)


def handshake(client, path, protocol, ticket, token):
    """A WebSocket upgrade with the ticket in the subprotocol header."""
    host, port = client.url[7:].rsplit(":", 1)
    sent = (f"GET {path} HTTP/1.1\r\nHost: {client.url[7:]}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
            f"Sec-WebSocket-Protocol: {protocol}, hostbox-ticket.{ticket}\r\n"
            f"Authorization: Bearer {token}\r\n\r\n")  # fmt: skip
    with socket.create_connection((host, int(port)), timeout=10) as sock:
        sock.sendall(sent.encode())
        return sock.recv(4096)


def test_every_line_reaches_stderr_in_one_format(tmp_path):
    process, owner, out, err = started(tmp_path)
    try:
        token = owner.create_token({"name": "a", "scope": "own"})
        assert mcp(owner, token["token"]).status_code == 200
    finally:
        stdout, stderr = stopped(process, out, err)
    lines = stderr.splitlines()
    assert "INFO root: a line from the root logger" in lines, stderr
    assert "INFO hostbox.said: a line from a module logger" in lines
    torn = "torn.json cannot be read (cut short): removed and treated as missing"
    assert f"WARNING hostbox.durable: {torn}" in lines
    by = f"by token {token['id']}"
    assert any(re.fullmatch(f"INFO hostbox.api.auth: POST /mcp req_\\S+ {by}", x)
               for x in lines), stderr  # fmt: skip
    assert any(x.startswith("INFO uvicorn.error: Started server") for x in lines)
    assert re.search(ACCESS.format(200), stdout, re.M)
    assert "DEBUG" not in stderr
    assert f"WARNING hostbox.said: {ESCAPED}" in lines
    assert "ValueError: first line\\n<6>INFO forged: by a guest" in lines
    assert not any(x.startswith(("<6>", "INFO forged")) for x in lines)


def test_no_line_holds_a_token_or_a_secret_even_at_debug(tmp_path):
    process, owner, out, err = started(tmp_path, HOSTBOX_LOG_LEVEL="debug")
    try:
        token = owner.create_token({"name": "a", "scope": "all", "expiresInDays": 1})
        owner.put_secret("KEY", {"value": SECRET, "hosts": ["api.example.com"]})
        egress = {"mode": "allowlist", "hosts": ["api.example.com"]}
        agent = Client(owner.url, token["token"])
        asked = {"name": "m", "templateId": "desktop", "secrets": ["KEY"]}
        made = agent.create(asked | {"egress": egress})
        machine = agent.settle(made)["id"]
        assert mcp(owner, token["token"]).status_code == 200
        assert mcp(owner, "hba_" + "x" * 43).status_code == 401
        port = owner.access(machine, 8080)
        vnc = owner.request("POST", f"/v1/machines/{machine}/access",
                            body={"purpose": "vnc"})  # fmt: skip
        for path, protocol, ticket in (
            (port["url"], "hostbox-port.v1", port["ticket"]),
            (vnc["url"], "hostbox-vnc.v1", vnc["ticket"]),
        ):
            assert handshake(owner, path, protocol, ticket, token["token"])
    finally:
        stdout, stderr = stopped(process, out, err)
    said = stdout + stderr
    assert "DEBUG hostbox.said: a debug line from hostbox" in stderr
    assert "DEBUG asyncio" not in said and "DEBUG uvicorn" not in said
    tickets = (port["ticket"], vnc["ticket"])
    for value in (owner.token, token["token"], SECRET, "hba_" + "x" * 43, *tickets):
        assert value not in said
    assert "hostboxsec_" not in said and "PRIVATE KEY" not in said


def test_the_journal_reads_each_line_at_its_level(tmp_path):
    process, owner, out, err = started(tmp_path, journal=True)
    try:
        assert mcp(owner, "hba_" + "x" * 43).status_code == 401
    finally:
        stdout, stderr = stopped(process, out, err)
    lines = stderr.splitlines()
    assert "<6>INFO root: a line from the root logger" in lines
    failed = lines.index("<3>ERROR root: holder pass failed")
    assert lines[failed + 1] == "<3>Traceback (most recent call last):"
    assert "<3>ValueError: first line\\n<6>INFO forged: by a guest" in lines
    assert f"<4>WARNING hostbox.said: {ESCAPED}" in lines
    assert all(re.match(r"<\d>", x) for x in lines if "running on" not in x)
    assert re.search(ACCESS.format(401), stdout, re.M)


def test_a_log_level_hostboxd_has_not_is_refused(tmp_path):
    with pytest.raises(subprocess.CalledProcessError) as refused:
        subprocess.run(
            [sys.executable, "-m", "hostbox", "up", "--runtime", "fake"], check=True,
            env={"HOME": str(tmp_path), "PATH": os.environ["PATH"],
                 "HOSTBOX_PORT": "0", "HOSTBOX_LOG_LEVEL": "loud"},
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
    assert refused.value.returncode == REFUSED
    said = "hostbox: HOSTBOX_LOG_LEVEL is 'loud': set it to info or debug\n"
    assert refused.value.stderr == said


def test_a_library_set_to_debug_still_writes_no_debug_line():
    said = subprocess.run(
        [sys.executable, "-c", "import logging; from hostbox.daemon import logs\n"
         "logs(logging.DEBUG)\n"
         "for name in ('uvicorn.error', 'websockets.server', 'httpx', 'asyncio'):\n"
         "    logging.getLogger(name).setLevel(logging.DEBUG)\n"
         "    logging.getLogger(name).debug('< authorization: Bearer hba_x')\n"
         "logging.getLogger('hostbox.api').debug('ours')"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    assert said.stderr == "DEBUG hostbox.api: ours\n"


def test_an_access_line_holds_no_query_string():
    said = subprocess.run(
        [sys.executable, "-c", "import logging; from hostbox.daemon import logs\n"
         "logs(logging.INFO)\n"
         "logging.getLogger('uvicorn.access').info('%s - \"%s %s HTTP/%s\" %d',\n"
         "    '127.0.0.1:1', 'GET', '/healthz?token=hba_x&a=1', '1.1', 200)\n"
         "logging.getLogger('uvicorn.access').info('%s - \"%s %s HTTP/%s\" %d',\n"
         "    '127.0.0.1:1', 'GET', '/v1/machines', '1.1', 200)"],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    first, second = said.stdout.splitlines()
    assert "hba_x" not in first and '"GET /healthz?… HTTP/1.1" 200' in first
    assert '"GET /v1/machines HTTP/1.1" 200' in second
