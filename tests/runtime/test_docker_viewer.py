"""A person's viewer through a real hostboxd on Docker: the relay reaches Xvnc,
a ticket works once, and a key reaches the browser only on a control connection."""

import asyncio
import shlex
import struct
from functools import partial
from time import monotonic

import pytest
from test_docker_desktop import CONNECT, X
from test_exec_contract import listening
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli.template import build
from hostbox.client.client import Client
from hostbox.domain.types import Budget
from hostbox.runtime.base import ExecSpec
from hostbox.runtime.docker import DockerRuntime
from hostbox.store.store import Store

pytestmark = pytest.mark.docker
PAGE = ("data:text/html,<title>none</title>"
        "<body%20onkeydown=\"document.title='key%20'%2Bevent.key\">keys</body>")


@pytest.fixture
def desktop(tmp_path, docker_runtimes):
    build("desktop")
    store = Store(tmp_path / "db")
    docker_runtimes.install_ids["viewer"] = store.meta.install_id
    runtime = DockerRuntime(store.meta.install_id)
    host = Host(budget=Budget(max_instances=2, mem_budget_mib=4096, vcpu_budget=4))
    with listening(partial(create_app, store, runtime, host, "hbo_t")) as server:
        client = Client(server.url, "hbo_t")
        made = client.create({"name": "d", "templateId": "desktop", "memMiB": 2048})
        machine = client.settle(made, 180)
        with store.transaction() as tx:
            instance = tx.machine(machine["id"]).instance_id
        server.as_desktop = partial(run, runtime, instance)
        start = f"hostbox-desktop 1280 800 {shlex.quote(PAGE)}"
        assert server.as_desktop(start)[0] == 0
        began = monotonic()
        while not title(server).startswith("none") and monotonic() - began < 60:
            pass
        yield server, client, machine
    store.close()


def run(runtime, instance, line):
    async def ran():
        spec = ExecSpec(["bash", "-c", line], "/", {}, None, "desktop", 60)
        handle = await runtime.exec(instance, spec)
        out = b"".join([d async for s, d in handle.output() if s == "stdout"])
        return (await handle.wait()).exit_code, out.decode()

    return asyncio.run(ran())


async def view(client, asked, key=None) -> int:
    """Shades in the first drawn frame, after sending `key` down and up."""
    address, dial = client.socket(asked["url"])
    offered = ["hostbox-vnc.v1", f"hostbox-ticket.{asked['ticket']}"]
    async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
        held = bytearray()

        async def take(n):
            while len(held) < n:
                held.extend(await ws.recv())
            out = bytes(held[:n])
            del held[:n]
            return out

        assert await take(12) == b"RFB 003.008\n"
        await ws.send(b"RFB 003.008\n")
        assert await take(2) == b"\x01\x01"
        await ws.send(b"\x01")
        assert await take(4) == bytes(4)
        await ws.send(b"\x00")
        width, height, bpp = struct.unpack(">HHB", await take(5))
        await take(struct.unpack(">15xI", await take(19))[0])
        await ws.send(struct.pack(">BxHi", 2, 1, 0))
        if key:
            for down in (1, 0):
                await ws.send(struct.pack(">BBxxI", 4, down, ord(key)))
        await ws.send(struct.pack(">BBHHHH", 3, 0, 0, 0, width, height))
        assert (await take(2))[0] == 0
        shades = set()
        for _ in range(struct.unpack(">H", await take(2))[0]):
            _, _, w, h, encoding = struct.unpack(">HHHHi", await take(12))
            assert encoding == 0
            data = await take(w * h * bpp // 8)
            shades |= {data[i : i + 4] for i in range(0, len(data), 4)}
        await asyncio.sleep(1)
        return len(shades)


def title(server) -> str:
    return server.as_desktop(X + "xdotool getactivewindow getwindowname")[1]


def test_a_viewer_sees_the_screen_and_only_a_control_connection_types(desktop):
    server, client, machine = desktop
    access = f"/v1/machines/{machine['id']}/access"
    began, asked = monotonic(), client.request("POST", access, body={"purpose": "vnc"})
    shades = asyncio.run(view(client, asked, "v"))
    print(f"ticket to a drawn frame: {monotonic() - began:.1f}s, {shades} shades")
    assert shades > 32
    with pytest.raises(InvalidStatus) as again:
        asyncio.run(view(client, asked))
    assert again.value.response.status_code == 401
    print("view-only key sent; window title:", title(server))
    assert title(server).startswith("none")
    loose = client.request("POST", access, body={"purpose": "vnc", "viewOnly": False})
    asyncio.run(view(client, loose, "w"))
    print("key on a control ticket without control; title:", title(server))
    assert title(server).startswith("none")
    assert client.desktop("d", {})["running"] is True
    held = server.app.state.controls[machine["id"]]
    held.controller, held.holder = "human", "owner"
    acting = client.request("POST", access, body={"purpose": "vnc", "viewOnly": False})
    asyncio.run(view(client, acting, "c"))
    print("control key sent; window title:", title(server))
    assert title(server).startswith("key c")
    agent = client.exec("d", {"cmd": CONNECT + "/run/hostbox-desktop/vnc.sock"})
    print("agent at the VNC socket:", agent["exitCode"], agent["stderr"][-120:])
    assert agent["exitCode"] != 0 and "connected" not in agent["stdout"]
    listeners = client.exec("d", {"cmd": "awk '$4 == \"0A\"' /proc/net/tcp*"})
    assert listeners["stdout"] == ""
