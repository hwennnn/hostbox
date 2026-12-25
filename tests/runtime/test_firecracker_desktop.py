"""The desktop template as a Firecracker rootfs: a machine made and its screen started
through the API, and the wall of tests/runtime/test_docker_desktop.py checked in the
microVM, with a control that opens each check. Then a person watches the screen through
the relay, takes it from the agent, types, and hands it back, from a socket and from the
viewer page in the template's own headless Chromium on the host, all in one microVM."""

import asyncio
import hashlib
import os
import shlex
import shutil
import struct
import zlib
from functools import partial
from itertools import pairwise
from pathlib import Path
from threading import Thread
from time import monotonic, sleep, time

import httpx
import pytest
from firecracker_rig import FirecrackerUnderTest
from test_docker_desktop import (  # noqa: F401 (collected here too)
    CONNECT,
    EACH,
    WALL,
    X,
    run,
    test_agent_cannot_reach_the_screen_and_desktop_can,
    test_the_desktop_with_one_page_fits_its_memory,
    test_the_screen_runs_as_desktop_on_a_read_only_root,
    test_vnc_and_x_listen_on_unix_sockets_alone,
    test_x_asks_for_its_cookie_and_only_an_ancestor_reads_memory,
)
from test_docker_screen_page import (  # noqa: F401 (collected here too)
    HEARD,
    chromium,
    test_the_page_paints_takes_control_types_and_hands_back,
)
from test_docker_viewer import AGENT, PAGE, title, view
from test_docker_viewer import KEY as SHIFT_Z
from test_exec_contract import Listening
from test_pool_script import until
from test_screen_chrome import HELD, SAID, opened
from websockets.exceptions import InvalidStatus

import hostbox.api.desktop as desktop_api
from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli.template import build, export
from hostbox.client.client import Client, HostboxError
from hostbox.domain.types import Budget
from hostbox.runtime.base import ExecSpec
from hostbox.runtime.firecracker import SLICE
from hostbox.store.store import Store

pytestmark = pytest.mark.kvm
ACT = {"purpose": "vnc", "viewOnly": False}
KEY, VALUE = "DESKTOP_ENV_PROBE", "machine-env-must-stay-with-agent"
TARGETS = (
    "/data/desktop /data/desktop/chromium /data/desktop/chromium/Default "
    "/data/desktop/Xauthority /run/hostbox-desktop /run/hostbox-desktop/vnc.sock "
    "/tmp/.X11-unix /tmp/.X11-unix/X0 /tmp/org.chromium.* "
    "/tmp/org.chromium.*/SingletonSocket"
)
MODES = "/data/desktop/modes"
OPEN = (
    f"stat -c '%a %n' {TARGETS} >{MODES} && for n in {TARGETS}; do "
    'if [ -d "$n" ]; then chmod 755 "$n"; else chmod 666 "$n"; fi; done'
)
SHUT = f"while read m n; do chmod $m $n; done <{MODES} && rm {MODES}"
# A process's environment is readable only by its own uid, which desktop cannot open.
OPENED = sorted(set(WALL) - {"the environment of Xvnc"})
OPEN_PAGE = (
    f"{X}HOME=/data/desktop setsid chromium --no-sandbox --user-data-dir="
    f"/data/desktop/chromium -- {shlex.quote(PAGE)} >/dev/null 2>&1 &"
)
KEYS_DOWN = (
    X + "python3 -c \"import ctypes as c; x = c.CDLL('libX11.so.6'); "
    "x.XOpenDisplay.restype = c.c_void_p; k = (c.c_char * 32)(); "
    "x.XQueryKeymap(c.c_void_p(x.XOpenDisplay(None)), k); "
    "print(sum(bin(b).count('1') for b in k.raw))\""
)
# Prints each key X takes (raw, so under a grab too), each title of the window, and a
# beat, at the X server's own time of the event moved onto the guest's clock.
WATCH = """import ctypes as c, select, sys, time
x, xi, w = c.CDLL('libX11.so.6'), c.CDLL('libXi.so.6'), c.c_ulong(int(sys.argv[1]))
x.XOpenDisplay.restype = x.XDefaultRootWindow.restype = c.c_ulong
d = c.c_void_p(x.XOpenDisplay(None))
class Mask(c.Structure): _fields_ = [('id', c.c_int), ('n', c.c_int), ('m', c.c_char_p)]
xi.XIQueryVersion(d, c.byref(c.c_int(2)), c.byref(c.c_int(2)))
root = c.c_ulong(x.XDefaultRootWindow(d))
xi.XISelectEvents(d, root, c.byref(Mask(0, 2, b'\\0 ')), 1)
x.XSelectInput(d, w, c.c_long(1 << 22))
e, got, beat = (c.c_ulong * 24)(), [c.c_ulong() for _ in range(5)], 0
named = x.XInternAtom(d, b'_NET_WM_NAME', 0)
def say(kind, ms, text=''):
    now = time.time()
    at = now - (time.monotonic() * 1000 - ms) / 1000
    print(kind, at if now - 5 < at < now + 0.05 else now, now, text, flush=True)
def title(ms):
    x.XGetWindowProperty(d, w, c.c_ulong(named), 0, 256, 0, 0, *map(c.byref, got))
    say('title', ms, c.string_at(got[4].value or 0, got[2].value).decode())
title(0)
while True:
    if time.time() > beat:
        beat = time.time() + 0.5
        say('beat', 0)
    if not x.XPending(d):
        select.select([x.XConnectionNumber(d)], [], [], 0.5)
        continue
    x.XNextEvent(d, e)
    kind = c.cast(e, c.POINTER(c.c_int))
    if kind[0] == 35 and kind[9] == 13 and x.XGetEventData(d, e):
        say('x', c.cast(e[6], c.POINTER(c.c_ulong))[5])
        x.XFreeEventData(d, e)
    elif kind[0] == 28 and e[5] == named:
        title(e[6])
"""


class Watch:
    """One process in the guest for the whole module, so a key is timed and heard
    with no exec in the guest while it travels."""

    def __init__(self, machine):
        window = machine.as_desktop(f"{X}xdotool getactivewindow")[1].split()[0]
        line = f"{X}exec python3 -u -c {shlex.quote(WATCH)} {window}"
        self.lines, self.err, self.machine = [], [], machine
        spec = ExecSpec(["bash", "-c", line], "/", {}, None, "desktop", 3600)
        Thread(target=asyncio.run, args=(self.read(spec),), daemon=True).start()
        until = monotonic() + 30
        while not self.lines and monotonic() < until:
            sleep(0.1)
        assert self.lines, self.err

    async def read(self, spec):
        rest, handle = b"", await self.machine.exec(None, spec)
        async for stream, data in handle.output():
            if stream == "stderr":
                self.err.append(data)
                continue
            *done, rest = (rest + data).split(b"\n")
            self.lines += [(time(), *x.decode().split(" ", 3)) for x in done]

    def title(self) -> str:
        return [x[4] for x in self.lines if x[1] == "title"][-1]

    def at(self, kind, since, text="", seconds=HEARD):
        """The host's time of the first such event after `since`, or None."""
        until = monotonic() + seconds
        while True:
            lines = list(self.lines)
            lag = min(t - float(read) for t, k, _, read, _ in lines if k == "beat")
            for _, k, at, _, said in lines:
                if k == kind and float(at) + lag >= since and said.startswith(text):
                    return float(at) + lag
            if monotonic() > until:
                return None
            sleep(0.05)


class Machine:
    """The runtime, at the instance the API made, as the Docker tests reach `i-d`."""

    def __init__(self, runtime, instance):
        self.runtime, self.instance = runtime, instance

    async def exec(self, _, spec):
        return await self.runtime.exec(self.instance, spec)

    async def open_stream(self, _, target):
        return await self.runtime.open_stream(self.instance, target)

    async def stats(self, _):
        return await self.runtime.stats(self.instance)

    def as_desktop(self, line):
        code, out, _ = asyncio.run(run(self, "desktop", line))
        return code, out.decode()

    def __iter__(self):
        """As the Docker viewer tests take their desktop: server, client, machine."""
        return iter((self, self.client, self.made))


def heard(server, said: str, seconds: float = 10) -> str:
    began, w = monotonic(), server.watch
    while not (now := w.title()).startswith(said) and monotonic() - began < seconds:
        sleep(0.05)
    print(f"{now.strip()!r} after {monotonic() - began:.1f}s")
    return now


def idle(machine, seconds: float) -> float:
    """The share of the guest's CPU time that was idle over `seconds`."""
    ticks = []
    for wait in (seconds, 0):
        ticks.append(machine.as_desktop("head -1 /proc/stat")[1].split()[1:])
        sleep(wait)
    spent = [int(b) - int(a) for a, b in zip(*ticks, strict=True)]
    return spent[3] / sum(spent)


def shades(png: bytes) -> int:
    idat, at = b"", 8
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at : at + 8])
        idat += png[at + 8 : at + 8 + size] if kind == b"IDAT" else b""
        at += size + 12
    return len(set(zlib.decompress(idat)))


def drawn(client, began):
    """Under nested KVM each first touch of guest memory costs about 0.3 ms, and
    Chromium's first frame there took 108 to 382 seconds."""
    said = None
    while monotonic() - began < 600:
        try:
            png = client.screenshot("d")
        except HostboxError as error:
            said, png = error, None
        if png and shades(png) > 32:
            print(f"start to a drawn screenshot: {monotonic() - began:.1f}s")
            return png
        sleep(0.2)
    raise AssertionError(f"no drawn screenshot in 600 seconds: {said}")


@pytest.fixture(scope="module")
def desktop(firecracker_template, tmp_path_factory):
    root, base = firecracker_template
    build("desktop")
    rootfs = root / "desktop.ext4"
    export("desktop", Path(os.environ["HOSTBOX_AGENT"]), rootfs)
    hexdigest = hashlib.file_digest(rootfs.open("rb"), "sha256").hexdigest()
    print(f"desktop rootfs: {rootfs.stat().st_size >> 20} MiB")
    rootfs.rename(root / "templates" / f"desktop-{hexdigest}.ext4")
    store = Store(tmp_path_factory.mktemp("store") / "db")
    runtime = FirecrackerUnderTest(store.meta.install_id, root, base)
    host = Host(budget=Budget(max_instances=1, mem_budget_mib=4096, vcpu_budget=2))
    server = Listening(partial(create_app, store, runtime, host, "hbo_t"))
    try:
        client = Client(server.url, "hbo_t")
        listed = client.request("GET", "/v1/templates")["templates"]
        found = {x["id"]: (x["desktop"], x["minMemMiB"], x["vcpus"]) for x in listed}
        assert found["desktop"] == (True, 2048, 2), found
        body = {"name": "d", "templateId": "desktop", "env": {KEY: VALUE}}
        made = client.create(body)
        machine = client.settle(made, 120)
        assert machine["capabilities"]["desktop"] is True, machine
        assert machine["spec"]["vcpus"] == 2, machine["spec"]
        began = monotonic()
        on = client.desktop("d", {"action": "start"})
        print(f"desktop start answered in {monotonic() - began:.1f}s")
        assert (on["running"], on["width"], on["height"]) == (True, 1280, 800)
        shot = tmp_path_factory.mktemp("shot") / "desktop.png"
        shot.write_bytes(drawn(client, began))
        print(f"screenshot: {shot}")
        instance = asyncio.run(runtime.list_instances())[0].instance_id
        machine = Machine(runtime, instance)
        machine.shot, machine.uid = shot, runtime._read(instance).uid
        machine.url, machine.client, machine.made = server.url, client, made
        assert machine.as_desktop(OPEN_PAGE)[0] == 0
        machine.watch = Watch(machine)  # The page opens as a tab of the same window.
        assert heard(machine, "none", 120).startswith("none"), title(machine)
        began = monotonic()  # Chromium works on for minutes after its first frame.
        while idle(machine, 5) < 0.5 and monotonic() - began < 900:
            pass
        print(f"then a guest half idle after {monotonic() - began:.0f}s")
        yield machine
    finally:
        server.stop()
        runtime.lose_every_instance()
        shutil.rmtree(root / "installs" / runtime.install_id)
        store.close()


def test_chromium_draws_and_the_api_takes_a_1280x800_screenshot(desktop):
    png = desktop.shot.read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert struct.unpack(">II", png[16:24]) == (1280, 800)

    async def scenario():
        _, flags, _ = await run(desktop, "agent", "pgrep -au desktop chromium")
        assert b"--no-sandbox" in flags and b"remote-debugging" not in flags

    asyncio.run(scenario())


def test_the_machines_env_reaches_agent_alone(desktop):
    line = (
        f"n=0; for p in $(pgrep -u desktop); do grep -qa {VALUE} /proc/$p/environ "
        "2>/dev/null && echo leaked $p; n=$((n+1)); done; echo $n"
    )

    async def scenario():
        said = await run(desktop, "agent", f"printenv {KEY}")
        assert said[1] == f"{VALUE}\n".encode(), said
        assert (await run(desktop, "desktop", f"printenv {KEY}"))[0] == 1
        mine = await run(desktop, "agent", f"grep -qa {VALUE} /proc/self/environ")
        assert mine[0] == 0, mine
        _, out, _ = await run(desktop, "desktop", line)
        print(out.decode())
        assert b"leaked" not in out and int(out.split()[-1]) > 2, out

    asyncio.run(scenario())


def test_each_wall_check_lets_agent_through_once_desktop_opens_it(desktop):
    async def scenario():
        opened = await run(desktop, "desktop", OPEN)
        assert opened[0] == 0, opened
        try:
            for act in OPENED:
                theirs = await run(desktop, "agent", WALL[act])
                print("opened:", act, theirs)
                assert theirs[0] == 0 and theirs[1].strip() not in (b"", b"0"), act
        finally:
            shut = await run(desktop, "desktop", SHUT)
            assert shut[0] == 0, shut
        for act in OPENED:
            theirs = await run(desktop, "agent", WALL[act])
            assert theirs[0] != 0 or theirs[1].strip() in (b"", b"0"), (act, theirs)

    asyncio.run(scenario())


def test_the_idle_guest_with_its_screen_up(desktop):
    async def scenario():
        await asyncio.sleep(10)
        stats = await desktop.stats("d")
        host = int((SLICE / str(desktop.uid) / "memory.current").read_text())
        _, rss, _ = await run(desktop, "desktop", EACH.format(".", "status")
                              + " | awk '/^VmRSS:/{s+=$2} END{print s}'")  # fmt: skip
        used, of = stats.mem_bytes >> 20, stats.mem_limit_bytes >> 20
        print(f"guest used {used} MiB of {of}, desktop RSS {int(rss) >> 10} MiB,",
              f"host cgroup {host >> 20} MiB")  # fmt: skip
        assert stats.mem_bytes < 2048 << 20

    asyncio.run(scenario())


def test_a_person_takes_the_microvms_screen_and_the_agents_input_ends(
    desktop, monkeypatch
):
    server, client, _ = desktop
    access = f"/v1/machines/{client.machine('d')['id']}/access"
    if client.desktop("d", {})["controller"] != "agent":  # The page's test stopped.
        client.desktop("d", {"action": "takeover"})
        client.desktop("d", {"action": "handback"})
    before = server.watch.title()
    began, asked = monotonic(), client.request("POST", access, body={"purpose": "vnc"})
    shades, whole = asyncio.run(view(client, asked, "v"))
    print(f"ticket to a drawn frame: {whole - began:.2f}s, {shades} shades")
    assert shades > 32
    with pytest.raises(InvalidStatus) as again:
        asyncio.run(view(client, asked))
    assert again.value.response.status_code == 401
    loose = client.request("POST", access, body=ACT)
    asyncio.run(view(client, loose, "w"))
    said = heard(server, "key w", HEARD)
    print("keys on a view-only and an unheld control connection:", said)
    assert said == before
    agent = Client(client.url, client.create_token(AGENT)["token"])
    for body in ({"type": "click", "x": 640, "y": 400}, {"type": "type", "text": "-q"}):
        assert agent.desktop_action("d", body) == {"ok": True}
    assert heard(server, "key q", HEARD).startswith("key q"), title(server)
    left = f"{X}setsid xdotool type --delay 300 -- {'y' * 900} >/dev/null 2>&1 &"
    assert server.as_desktop(left)[0] == 0
    assert heard(server, "key y", HEARD).startswith("key y"), title(server)
    held = server.as_desktop(X + "xdotool keydown x && " + KEYS_DOWN)
    print("agent input no call knows of, and x held; keys down:", held)
    assert held[0] == 0 and int(held[1]) >= 1
    with monkeypatch.context() as weak:  # Controls: no end-input step, a failed one.
        weak.setattr(desktop_api, "ended", lambda *_: asyncio.sleep(0, True))
        assert client.desktop("d", {"action": "takeover"})["yours"] is True
        gone = server.as_desktop("pgrep -f '^xdotool type'")
        keys = server.as_desktop(KEYS_DOWN)
        print("with no end-input step: xdotool type", gone, "keys down", keys)
        assert gone[0] == 0 and int(keys[1]) >= 1 and server.watch.at("x", time())
        assert client.desktop("d", {"action": "handback"})["controller"] == "agent"
    with monkeypatch.context() as weak:
        weak.setattr(desktop_api, "END_INPUT", "exit 1")
        with pytest.raises(HostboxError) as unsure:
            client.desktop("d", {"action": "takeover"})
        print("a takeover the guest does not confirm:", unsure.value.error["message"])
        assert unsure.value.code == "host_unavailable"
        acting = client.request("POST", access, body=ACT)
        began = time()
        asyncio.run(view(client, acting, "n"))
        assert server.watch.at("title", began, "key n", 10) is None
    began, took = monotonic(), client.desktop("d", {"action": "takeover"})
    print(f"takeover answered in {monotonic() - began:.1f}s: {took}")
    assert took["yours"] is True
    gone = server.as_desktop("pgrep -af '^xdotool type'")
    keys = server.as_desktop(KEYS_DOWN)
    print("after the takeover: xdotool type", gone, "keys down", keys)
    assert gone[0] == 1 and keys == (0, "0\n")
    assert server.watch.at("x", time(), seconds=2) is None
    calls = (lambda: agent.screenshot("d"), lambda: agent.desktop_action("d", SHIFT_Z))
    for call in calls:
        with pytest.raises(HostboxError) as blind:
            call()
        print("agent during the takeover:", blind.value.error["message"])
        assert blind.value.code == "control_held"
    acting = client.request("POST", access, body=ACT)
    asyncio.run(view(client, acting, "c"))
    print("control key sent:", said := heard(server, "key c", HEARD))
    assert said.startswith("key c")
    assert client.desktop("d", {"action": "handback"})["controller"] == "agent"
    assert agent.screenshot("d").startswith(b"\x89PNG")
    acting = client.request("POST", access, body=ACT)
    asyncio.run(view(client, acting, "e"))
    said = heard(server, "key e", HEARD)
    print("control key after the hand-back:", said)
    assert said.startswith("key c")
    them = client.exec("d", {"cmd": CONNECT + "/run/hostbox-desktop/vnc.sock"})
    print("agent at the VNC socket:", them["exitCode"], them["stderr"][-120:])
    assert them["exitCode"] != 0 and "connected" not in them["stdout"]
    listeners = client.exec("d", {"cmd": "awk '$4 == \"0A\"' /proc/net/tcp*"})
    assert listeners["stdout"] == ""


def test_where_a_key_spends_its_time(desktop, chromium, monkeypatch):  # noqa: F811
    """One key at a time by each way in, each hop on the host's clock: sent, written
    to the guest by the relay, taken by X, and set as the page's title. X>bytes is
    the next bytes the relay reads from the guest, which is not a decoded frame."""
    server, client, _ = desktop
    taps, opening = [], server.runtime.open_stream

    async def tapped(instance, target):
        reader, writer = await opening(instance, target)
        read, write = reader.read, writer.write

        async def out(n):
            data = await read(n)
            taps.append((time(), "out", data[:1]))
            return data

        def into(data):
            taps.append((time(), "in", data[:1]))
            write(data)

        reader.read, writer.write = out, into
        return reader, writer

    monkeypatch.setattr(server.runtime, "open_stream", tapped)

    def tap(way, since):
        return next((t for t, w, b in list(taps) if w == way and t >= since
                     and (way == "out" or b == b"\x04")), None)  # fmt: skip

    print("way    key  send>relay relay>X X>title X>bytes  total")

    def timed(way, letter, began, relayed=None):
        x = server.watch.at("x", began)
        said = server.watch.at("title", began, f"key {letter}")
        frame = x and tap("out", x)
        hops = [began, relayed, x, said]
        row = [f"{b - a:6.2f}" if a and b else "     -" for a, b in pairwise(hops)]
        row.append(f"{frame - x:6.2f}" if frame else "     -")
        assert said, f"the page never said key {letter} sent by {way}"
        total = f"{said - began:6.2f}"
        print(f"{way:7} {letter} {' '.join(row)} {total}")

    for letter in "fgh":
        began = time()
        server.as_desktop(f"{X}xdotool key {letter}")
        timed("xdotool", letter, began)
        sleep(1)
    client.desktop("d", {"action": "takeover"})
    access = f"/v1/machines/{client.machine('d')['id']}/access"
    for letter in "jkl":
        acting = client.request("POST", access, body=ACT)
        began = time()
        asyncio.run(view(client, acting, letter))
        timed("rfb", letter, began, tap("in", began))
        sleep(1)
    client.desktop("d", {"action": "handback"})
    tab = chromium
    owner = {"Authorization": "Bearer hbo_t"}
    tab.owner, tab.url = httpx.Client(base_url=server.url, headers=owner), server.url
    opened(tab, "d", "t")
    until(lambda: tab.js(f"{SAID} === 'connected'"), "a drawn frame")
    tab.click("#take")
    until(lambda: tab.js(HELD), "control")
    sleep(2)
    for letter in "mop":
        began = time()
        for kind in ("keyDown", "keyUp"):
            tab("Input.dispatchKeyEvent", type=kind, key=letter, text=letter,
                code=f"Key{letter.upper()}")  # fmt: skip
        timed("page", letter, began, tap("in", began))
        sleep(1)
    tab.click("#take")
    print(f"the guest's CPU idle after them: {idle(server, 2):.0%}")
