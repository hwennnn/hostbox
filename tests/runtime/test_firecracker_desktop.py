"""The desktop template as a Firecracker rootfs: a machine made and its screen started
through the API, and the wall of tests/runtime/test_docker_desktop.py checked in the
microVM, with a control that opens each check."""

import asyncio
import hashlib
import os
import shutil
import struct
import zlib
from functools import partial
from pathlib import Path
from time import monotonic, sleep

import pytest
from firecracker_rig import FirecrackerUnderTest
from test_docker_desktop import (  # noqa: F401 (collected here too)
    EACH,
    WALL,
    run,
    test_agent_cannot_reach_the_screen_and_desktop_can,
    test_the_desktop_with_one_page_fits_its_memory,
    test_the_screen_runs_as_desktop_on_a_read_only_root,
    test_vnc_and_x_listen_on_unix_sockets_alone,
    test_x_asks_for_its_cookie_and_only_an_ancestor_reads_memory,
)
from test_exec_contract import Listening

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli.template import build, export
from hostbox.client.client import Client, HostboxError
from hostbox.domain.types import Budget
from hostbox.runtime.firecracker import SLICE
from hostbox.store.store import Store

pytestmark = pytest.mark.kvm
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


def shades(png: bytes) -> int:
    idat, at = b"", 8
    while at < len(png):
        size, kind = struct.unpack(">I4s", png[at : at + 8])
        idat += png[at + 8 : at + 8 + size] if kind == b"IDAT" else b""
        at += size + 12
    return len(set(zlib.decompress(idat)))


def drawn(client, began):
    """Under nested KVM each first touch of guest memory costs about 0.3 ms, and
    Chromium's first frame there took 108 to 198 seconds."""
    said = None
    while monotonic() - began < 300:
        try:
            png = client.screenshot("d")
        except HostboxError as error:
            said, png = error, None
        if png and shades(png) > 32:
            print(f"start to a drawn screenshot: {monotonic() - began:.1f}s")
            return png
        sleep(0.2)
    raise AssertionError(f"no drawn screenshot in 300 seconds: {said}")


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
        found = {x["id"]: (x["desktop"], x["minMemMiB"]) for x in listed}
        assert found["desktop"] == (True, 2048), found
        body = {"name": "d", "templateId": "desktop", "env": {KEY: VALUE}}
        made = client.create(body)
        machine = client.settle(made, 120)
        assert machine["capabilities"]["desktop"] is True, machine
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
