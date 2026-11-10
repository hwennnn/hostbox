import asyncio
import os
import shutil
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from hostbox.runtime import base
from hostbox.runtime import firecracker as fc
from hostbox.runtime.firecracker import FirecrackerRuntime

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="O_PATH is Linux's")
ANSWERS = {"fc.sock": b"HTTP/1.1 204 No Content\r\n\r\n", "v.sock": b"OK 1\n"}
CALLS = {
    "fc.sock": lambda runtime, vm: runtime._api(vm, "PATCH", "/vm", {}),
    "v.sock": lambda runtime, vm: runtime._connect(vm),
}


@pytest.fixture
def jailed():
    """A jail whose VMM is this test's own uid, so only the socket's kind tells."""
    root = Path(tempfile.mkdtemp(prefix="hb-", dir="/tmp"))
    runtime = FirecrackerRuntime("ours", root, "/usr/bin/true", "/usr/bin/true")
    vm = fc._Vm("i-a", "m-a", os.getuid(), "r", {}, "2026-01-01T00:00:00", "ready", 256)
    jail = runtime._jail(vm)
    jail.mkdir(parents=True)
    runtime._jail = lambda _: jail
    yield runtime, vm, root
    shutil.rmtree(root)


async def _calls(runtime, vm, name, served):
    """Serves a socket at each path in served, then makes the call to name. Returns
    what the call raised, if anything, and the paths it reached."""
    reached = []

    def answer(path):
        async def reply(reader, writer):
            reached.append(path)
            await reader.read(1)
            writer.write(ANSWERS[name])
            await writer.drain()
            writer.close()

        return reply

    servers = [await asyncio.start_unix_server(answer(p), p) for p in served]
    try:
        result = await CALLS[name](runtime, vm)
        if name == "v.sock":
            result[1].close()
        return None, reached
    except base.RuntimeUnavailable as error:
        return error, reached
    finally:
        for server in servers:
            server.close()


@pytest.mark.parametrize("name", ["fc.sock", "v.sock"])
def test_a_socket_swapped_for_a_symlink_is_refused(jailed, name):
    runtime, vm, root = jailed
    socket = runtime._jail(vm) / name
    raised, reached = asyncio.run(_calls(runtime, vm, name, [socket]))
    assert (raised, reached) == (None, [socket])

    socket.unlink(missing_ok=True)
    decoy = root / "decoy.sock"
    socket.symlink_to(decoy)
    raised, reached = asyncio.run(_calls(runtime, vm, name, [decoy]))
    assert "not the VMM's socket" in str(raised)
    assert reached == []


@pytest.mark.parametrize("name", ["fc.sock", "v.sock"])
def test_a_socket_swapped_for_a_file_is_refused(jailed, name):
    runtime, vm, _ = jailed
    (runtime._jail(vm) / name).write_text("")
    raised, _ = asyncio.run(_calls(runtime, vm, name, []))
    assert "not the VMM's socket" in str(raised)


@pytest.mark.parametrize("name", ["fc.sock", "v.sock"])
def test_a_socket_another_uid_owns_is_refused(jailed, name):
    runtime, vm, _ = jailed
    socket = runtime._jail(vm) / name
    other = replace(vm, uid=vm.uid + 1)
    raised, reached = asyncio.run(_calls(runtime, other, name, [socket]))
    assert "not the VMM's socket" in str(raised)
    assert reached == []



@pytest.mark.parametrize("name", ["fc.sock", "v.sock"])
def test_a_socket_replaced_after_the_check_receives_nothing(jailed, monkeypatch, name):
    runtime, vm, root = jailed
    socket = runtime._jail(vm) / name
    replacement = root / "replacement.sock"
    held_socket = fc._held_socket
    swapped = []

    def then_swap(jail, held_name, uid):
        held = held_socket(jail, held_name, uid)
        swapped.append(replacement.stat().st_ino)
        replacement.rename(socket)
        return held

    monkeypatch.setattr(fc, "_held_socket", then_swap)
    raised, reached = asyncio.run(_calls(runtime, vm, name, [socket, replacement]))
    assert swapped == [socket.stat().st_ino]
    assert (raised, reached) == (None, [socket])
