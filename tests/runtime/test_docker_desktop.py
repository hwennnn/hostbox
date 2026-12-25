"""The desktop template on a real engine, in a machine with its own hardening."""

import asyncio
import fcntl
import struct
import tempfile
import zlib
from pathlib import Path

import pytest
from docker_rig import DockerRun

from hostbox.cli.template import build
from hostbox.runtime import base, uid_claims
from hostbox.runtime.docker import DockerRuntime

pytestmark = pytest.mark.docker

WIDTH, HEIGHT, MEM_MIB = 1280, 800, 2048
PAGE = (
    'data:text/html,<body style="margin:0;background:%23c03">'
    '<div style="width:50%25;height:100vh;background:%2306c"></div></body>'
)
X = "export DISPLAY=:0 XAUTHORITY=/data/desktop/Xauthority; "
CONNECT = (
    'python3 -c "import socket,sys; s=socket.socket(socket.AF_UNIX); '
    "s.connect(sys.argv[1].replace('@', chr(0))); print('connected')\" "
)
XVNC = "$(pgrep -xu desktop Xvnc)"
MEM = (
    'python3 -c "import sys,subprocess as s; pid=sys.argv[1] if sys.argv[1:] else '
    "s.Popen(['sleep','9']).pid; f=open(f'/proc/{pid}/mem','rb'); "
    "f.seek(int(open(f'/proc/{pid}/maps').read().split('-')[0],16)); "
    'print(len(f.read(1)))" '
)
EACH = "for p in $(pgrep -u desktop {}); do cat /proc/$p/{}; done 2>/dev/null"
WALL = {
    "the X authority file": "cat /data/desktop/Xauthority | wc -c",
    "the browser profile": "ls /data/desktop/chromium/Default",
    "the VNC socket": CONNECT + "/run/hostbox-desktop/vnc.sock",
    "the X socket": CONNECT + "/tmp/.X11-unix/X0",
    "the browser's socket": CONNECT + "$(ls -d /tmp/org.chromium.*)/SingletonSocket",
    "xdotool": X + "xdotool getmouselocation",
    "the screenshot tool": X + "scrot - | wc -c",
    "the environment of Xvnc": f"tr '\\0' '\\n' </proc/{XVNC}/environ | grep DISPLAY",
}


async def run(runtime, user, line):
    spec = base.ExecSpec(["bash", "-c", line], "/", {}, None, user, 60)
    handle = await runtime.exec("i-d", spec)
    said = [chunk async for chunk in handle.output()]
    out = b"".join(data for stream, data in said if stream == "stdout")
    err = b"".join(data for stream, data in said if stream == "stderr")
    return (await handle.wait()).exit_code, out, err


async def pixel(runtime, x, y):
    """A 1x1 PNG's one pixel is its raw bytes whatever the row's filter."""
    _, png, _ = await run(runtime, "desktop", X + f"scrot -a {x},{y},1,1 -")
    return zlib.decompress(png[png.index(b"IDAT") + 4 :])[1:4].hex()


async def started(runtime):
    await runtime.ensure_disk("m-d", 2, None)
    await runtime.ensure_instance(base.InstanceSpec(
        "i-d", "m-d", runtime.install_id, "r", runtime.desktop, 2, MEM_MIB,
        base.NoNetwork(), {}, False,
    ))  # fmt: skip
    line = f"hostbox-desktop {WIDTH} {HEIGHT} '{PAGE}'"
    assert (await run(runtime, "desktop", line))[0] == 0
    for _ in range(100):
        if await pixel(runtime, WIDTH // 4, HEIGHT - 100) == "0066cc":
            return runtime
        await asyncio.sleep(0.2)
    raise AssertionError("Chromium never drew the page")


@pytest.fixture(scope="module")
def desktop(tmp_path_factory):
    """One machine for the module, so Chromium starts once."""
    run, lock = DockerRun(), Path(tempfile.gettempdir()) / "hostbox-docker-tests.lock"
    with lock.open("w") as held, pytest.MonkeyPatch.context() as patch:
        fcntl.flock(held, fcntl.LOCK_EX)
        patch.setattr(uid_claims, "CLAIMS", tmp_path_factory.mktemp("run") / "uids")
        try:
            DockerRuntime.digest = getattr(DockerRuntime, "digest", 0) or build("base")
            runtime = run()
            runtime.desktop = build("desktop")
            yield asyncio.run(started(runtime))
        finally:
            run.clean()


def test_the_screen_runs_as_desktop_on_a_read_only_root(desktop):
    async def scenario():
        _, ps, _ = await run(desktop, "agent", "ps -eo uid=,user=,comm= | sort -u")
        print(ps.decode())
        uid = int((await run(desktop, "desktop", "id -u"))[1])
        rows = [row.split() for row in ps.decode().splitlines()]
        for name in ("Xvnc", "openbox", "chromium"):
            found = {(int(u), user) for u, user, comm in rows if comm == name}
            assert found == {(uid, "desktop")}, name
        assert (await run(desktop, "agent", "findmnt -no OPTIONS /"))[1][:3] == b"ro,"
        code, _, err = await run(desktop, "desktop", "touch /usr/local/bin/x")
        assert code and b"Read-only file system" in err

    asyncio.run(scenario())


def test_vnc_and_x_listen_on_unix_sockets_alone(desktop):
    async def scenario():
        _, ss, _ = await run(desktop, "desktop", "ss -ltnxH; cat /proc/net/tcp*")
        print(ss.decode())
        rows = [row.split() for row in ss.decode().splitlines()]
        listening = [row[4] for row in rows if row[1] == "LISTEN"]
        assert {"/run/hostbox-desktop/vnc.sock", "/tmp/.X11-unix/X0"} <= {*listening}
        assert not [x for x in listening if x[0] == "@" or ":" in x], listening
        assert "0A" not in [row[3] for row in rows if row[0][:-1].isdigit()]
        target = base.UnixSocket("/run/hostbox-desktop/vnc.sock", "desktop")
        reader, writer = await desktop.open_stream("i-d", target)
        assert await asyncio.wait_for(reader.readexactly(12), 10) == b"RFB 003.008\n"
        writer.close()
        target = base.UnixSocket(target.path, "agent")
        try:
            reader, writer = await desktop.open_stream("i-d", target)
        except base.RuntimeUnavailable:  # Firecracker's agent opens no stream
            return
        assert await asyncio.wait_for(reader.read(), 10) == b""
        writer.close()

    asyncio.run(scenario())


def test_chromium_draws_the_page_and_desktop_takes_a_screenshot(desktop):
    async def scenario():
        _, png, _ = await run(desktop, "desktop", X + "scrot -")
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        assert struct.unpack(">II", png[16:24]) == (WIDTH, HEIGHT)
        assert await pixel(desktop, WIDTH // 4, HEIGHT - 100) == "0066cc"
        assert await pixel(desktop, WIDTH * 3 // 4, HEIGHT - 100) == "cc0033"
        _, flags, _ = await run(desktop, "agent", "pgrep -au desktop chromium")
        assert b"--no-sandbox" in flags and b"remote-debugging-port" not in flags
        _, status, _ = await run(desktop, "desktop", EACH.format("chromium", "status"))
        filters = {row for row in status.splitlines() if row.startswith(b"Seccomp_f")}
        assert filters == {b"Seccomp_filters:\t1"}

    asyncio.run(scenario())


@pytest.mark.parametrize("act", sorted(WALL))
def test_agent_cannot_reach_the_screen_and_desktop_can(desktop, act):
    async def scenario():
        mine = await run(desktop, "desktop", WALL[act])
        theirs = await run(desktop, "agent", WALL[act])
        print(act, mine, theirs)
        assert mine[0] == 0 and mine[1].strip() not in (b"", b"0"), mine
        assert theirs[0] != 0 or theirs[1].strip() in (b"", b"0"), theirs

    asyncio.run(scenario())


def test_x_asks_for_its_cookie_and_only_an_ancestor_reads_memory(desktop):
    forged = "export XAUTHORITY=/tmp/forged-$(id -u); xauth add :0 . 0123456789abcdef; "
    one = ("Xvnc :1 -rfbunixpath /tmp/one -rfbport -1 </dev/null >/dev/null 2>&1 & "
           "echo $! >/run/hostbox-desktop/probe-pid;")

    async def scenario():
        for user in ("agent", "desktop"):
            for cookie in ("export XAUTHORITY=/dev/null; ", forged):
                line = f"export DISPLAY=:0; {cookie}xdotool getmouselocation"
                assert (await run(desktop, user, line))[0] != 0, (user, cookie)
            _, _, err = await run(desktop, user, CONNECT + "@/tmp/.X11-unix/X0")
            assert b"ConnectionRefusedError" in err, (user, err)
        await run(desktop, "desktop", one + " sleep 2")
        for user in ("agent", "desktop"):
            said = await run(desktop, user, CONNECT + "@/tmp/.X11-unix/X1")
            assert said[1] == b"connected\n", said
        await run(desktop, "desktop", "kill $(cat /run/hostbox-desktop/probe-pid)")
        assert (await run(desktop, "desktop", MEM))[1] == b"1\n"
        yama = "cat /proc/sys/kernel/yama/ptrace_scope"
        code, out, err = await run(desktop, "agent", yama)
        assert code == 0 or b"No such file or directory" in err, (code, out, err)
        scope = int(out) if code == 0 else 0
        print(f"Yama ptrace_scope={scope}" if code == 0 else "Yama is absent")
        for user in ("agent", "desktop"):
            code, out, err = await run(desktop, user, MEM + XVNC)
            if user == "desktop" and scope == 0:
                assert (code, out) == (0, b"1\n"), (code, out, err)
            else:
                assert b"PermissionError" in err, (user, err)

    asyncio.run(scenario())


def test_the_desktop_with_one_page_fits_its_memory(desktop):
    async def scenario():
        stats = await desktop.stats("i-d")
        pss = EACH.format(".", "smaps_rollup") + " | awk '/^Pss:/{s+=$2} END{print s}'"
        kib = int((await run(desktop, "desktop", pss))[1])
        print(f"cgroup {stats.mem_bytes >> 20} MiB, Pss {kib >> 10} MiB", stats.pids)
        assert max(kib << 10, stats.mem_bytes) < MEM_MIB << 20

    asyncio.run(scenario())
