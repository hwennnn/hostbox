"""The viewer page in a headless Chromium against a real desktop on Docker: it
paints a real frame, takes control, types, presses, drags, scrolls, and hands back.

The Chromium is the desktop template's own, in a container on the host's network,
removed afterward. HOSTBOX_SHOTS=DIR saves the page in each state."""

import json
import socket
import subprocess
from time import monotonic

import httpx
import pytest
from test_docker_viewer import desktop, title  # noqa: F401
from test_pool_script import Tab, until
from test_screen_chrome import CANVAS, HELD, HOLDS, SAID, TAKE, opened, shot
from websockets.sync.client import connect

pytestmark = pytest.mark.docker
IMAGE = "hostbox-template-desktop:latest"
SHADES = ("(c => { const d = new Uint32Array(c.getContext('2d').getImageData(0, 0, "
          "c.width, c.height).data.buffer); return new Set(Array.from({length: 4096}, "
          "(_, i) => d[Math.floor(i * d.length / 4096)])).size; })"
          "(document.getElementById('screen'))")  # fmt: skip
HEARD = 30


@pytest.fixture
def chromium():
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    flags = ["--headless=new", "--no-sandbox", f"--remote-debugging-port={port}",
             "--user-data-dir=/tmp/viewer", "about:blank"]  # fmt: skip
    run = ["docker", "run", "-d", "--rm", "--network", "host", "--label",
           "hostbox.test=screen-page", "--user", "1002", "-e", "HOME=/tmp",
           "--entrypoint", "chromium", IMAGE, *flags]  # fmt: skip
    container = subprocess.run(run, capture_output=True, text=True, check=True).stdout
    try:
        devtools = f"http://127.0.0.1:{port}"
        until(lambda: up(f"{devtools}/json/version"), "Chromium's DevTools port")
        made = httpx.put(f"{devtools}/json/new?about:blank").json()
        with connect(made["webSocketDebuggerUrl"], max_size=None) as ws:
            yield Tab(ws)
    finally:
        subprocess.run(["docker", "rm", "-f", container.strip()], capture_output=True)


def up(url: str) -> bool:
    try:
        return httpx.get(url).is_success
    except httpx.ConnectError:
        return False


def typed(tab, server, letter: str) -> str:
    for kind in ("keyDown", "keyUp"):
        tab("Input.dispatchKeyEvent", type=kind, key=letter, text=letter,
            code=f"Key{letter.upper()}")  # fmt: skip
    began = monotonic()
    while not title(server).startswith(f"key {letter}") and monotonic() - began < HEARD:
        pass
    print(f"after {monotonic() - began:.1f}s")
    return title(server)


def pointed(tab, server, kind: str, at, said: str, **more) -> bool:
    tab("Input.dispatchMouseEvent", type=kind, x=at[0], y=at[1], **more)
    began = monotonic()
    while not title(server).startswith(said) and monotonic() - began < HEARD:
        pass
    print(f"{kind} at {at} after {monotonic() - began:.1f}s:", heard := title(server))
    return heard.startswith(said)


def test_the_page_paints_takes_control_types_and_hands_back(desktop, chromium):  # noqa: F811
    server, client, _ = desktop
    tab, began = chromium, monotonic()
    owner = {"Authorization": "Bearer hbo_t"}
    tab.owner, tab.url = httpx.Client(base_url=server.url, headers=owner), server.url
    opened(tab, "d")
    until(lambda: tab.js(f"{SAID} === 'connected'"), "a drawn frame")
    print(f"page to a drawn frame: {monotonic() - began:.1f}s, {tab.js(SHADES)} shades")
    assert tab.js(SHADES) > 32
    shot(tab, "real-agent")
    tab.click("#take")
    until(lambda: tab.js(HELD), "control")
    assert tab.js(f"{TAKE}.textContent") == "Hand back"
    print("holding:", tab.js(HOLDS))
    shot(tab, "real-yours")
    for letter in "hi":
        print(f"typed {letter}; window title:", heard := typed(tab, server, letter))
        assert heard.startswith(f"key {letter}")
    box = f"{CANVAS}.getBoundingClientRect()"
    x, y = tab.js(f"(b => [b.x + b.width / 2, b.y + b.height / 2])({box})")
    left = {"button": "left", "clickCount": 1}
    assert pointed(tab, server, "mousePressed", (x, y), "down 0", **left)
    outside = (tab.js(f"{box}.x") / 2, y)
    tab("Input.dispatchMouseEvent", type="mouseMoved", x=outside[0], y=y, buttons=1)
    assert pointed(tab, server, "mouseReleased", outside, "up 0", **left)
    wheel = {"deltaX": 0, "deltaY": 120}
    assert pointed(tab, server, "mouseWheel", (x, y), "wheel 1", **wheel)
    tab.click("#take")
    until(lambda: tab.js(f"{HOLDS}.startsWith('The agent has control')"), "hand back")
    assert client.desktop("d", {})["controller"] == "agent"
    heard = typed(tab, server, "z")
    print("after the hand-back, typed z; window title:", heard)
    assert heard.startswith("wheel 1")
    shot(tab, "real-handed-back")
    print(json.dumps({"holds": tab.js(HOLDS), "take": tab.js(f"{TAKE}.textContent")}))
