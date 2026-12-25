import asyncio
import json
import re
import subprocess
import sys

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from hostbox.client.client import Client, HostboxError
from hostbox.runtime.fake import WEB

ACCESS, ASK = "/v1/machines/t/access", {"purpose": "port", "port": 8000}


def served(rig) -> httpx.Response:
    assert rig("jobs", "start", "t", "--", WEB).returncode == 0
    argv = ["port", "t", "8000", "--listen", "127.0.0.1:0"]
    process = subprocess.Popen(
        [sys.executable, "-m", "hostbox", *argv], env=rig.env(),
        stdout=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        port = re.search(r"127\.0\.0\.1:(\d+)", process.stdout.readline())[1]
        return httpx.get(f"http://127.0.0.1:{port}/", timeout=30, trust_env=False)
    finally:
        process.terminate()
        process.wait(10)


def test_a_guests_web_server_answers_at_the_owners_loopback(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    assert "Directory listing for /" in served(hostbox).raise_for_status().text


def test_an_agent_token_gets_no_port(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    made = hostbox("token", "create", "a", "--all", "--json")
    agent = json.loads(made.stdout)["token"]
    with pytest.raises(HostboxError) as refused:
        Client(hostbox.url, agent).request("POST", ACCESS, body=ASK)
    assert (refused.value.status, refused.value.code) == (403, "permission_denied")
    said = hostbox("port", "t", "8000", HOSTBOX_TOKEN=agent)
    assert (said.returncode, "permission_denied" in said.stderr) == (3, True)


async def opened(client: Client, port: str, ticket: str) -> bytes:
    address, dial = client.socket(f"/v1/machines/t/ports/{port}")
    offered = ["hostbox-port.v1", f"hostbox-ticket.{ticket}"]
    async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
        await ws.send(b"GET / HTTP/1.0\r\n\r\n")
        return await ws.recv()


def test_a_ticket_works_once_and_only_for_its_port(hostbox):
    assert hostbox("create", "--name", "t").returncode == 0
    assert hostbox("jobs", "start", "t", "--", WEB).returncode == 0
    client = Client(hostbox.url, (hostbox.home / ".hostbox/token").read_text())
    first, second = client.access("t", 8000), client.access("t", 8000)
    assert first["url"].endswith("/ports/8000")
    assert b"200 OK" in asyncio.run(opened(client, "8000", first["ticket"]))
    for port, ticket in (("8000", first["ticket"]), ("8001", second["ticket"])):
        with pytest.raises(InvalidStatus) as refused:
            asyncio.run(opened(client, port, ticket))
        assert refused.value.response.status_code == 401
