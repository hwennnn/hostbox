import asyncio
import errno
import os
import re
import struct
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hostbox.runtime import agent_client as wire
from hostbox.runtime import base, firecracker
from hostbox.runtime.firecracker import FirecrackerRuntime, _Vm

STATS = wire.frame(wire.STATS_RESULT, struct.pack(">5q", 0, 1, 2, 1, 0))
SET, SEEDED = wire.frame(wire.CLOCK_SET), wire.frame(wire.RESEEDED)
REFUSED = wire.frame(wire.RESEEDED, bytes([errno.EPERM]))
CLOSE, HANG = b"", b"hang"


@pytest.fixture
def guest(tmp_path, monkeypatch):
    """Each connection to the guest answers with the next of `guest.replies`, and
    `guest.sent` holds each frame the host wrote, as its kind and payload."""
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    replies, sent, calls = [], [], []

    async def connect(vm):
        reader, reply = asyncio.StreamReader(), replies.pop(0)
        if reply != HANG:
            reader.feed_data(reply)
            reader.feed_eof()
        write = lambda data: sent.append((data[0], data[5:]))  # noqa: E731
        return reader, SimpleNamespace(write=write, close=lambda: None)

    async def api(vm, method, path, body):
        calls.append((method, path, body))

    monkeypatch.setattr(runtime, "_connect", connect)
    monkeypatch.setattr(runtime, "_api", api)
    monkeypatch.setattr(runtime, "_unlink_image", lambda vm: calls.append("unlink"))
    monkeypatch.setattr(runtime, "_alive", lambda vm: True)
    monkeypatch.setattr(firecracker, "CLOCK_SECONDS", 0.05)
    vm = _Vm("i_1", "m_1", 1000, "run", {}, "2026-11-14T00:00:00+00:00", "booting", 256)
    return SimpleNamespace(
        runtime=runtime, replies=replies, sent=sent, calls=calls, vm=vm
    )


def ready(guest, *replies):
    guest.replies[:] = replies
    vm = asyncio.run(guest.runtime._wait_ready(guest.vm))
    assert guest.replies == [] and vm.phase == "ready"


def refused():
    return wire.frame(wire.CLOCK_SET, struct.pack(">q", time.time_ns() - 70 * 10**9))


def test_an_agent_without_the_clock_frame_is_ready_after_one_try(guest, caplog):
    ready(guest, STATS, CLOSE)
    assert caplog.messages == [f"i_1: {firecracker.OLD_AGENT}"]
    asyncio.run(guest.runtime.set_clocks())


def test_a_set_that_times_out_is_tried_again(guest, caplog):
    ready(guest, STATS, HANG, SET)
    assert caplog.messages == [] and not guest.runtime.unclocked


def test_a_set_that_never_succeeds_warns_once_and_a_later_tick_sets_it(guest, caplog):
    ready(guest, STATS, refused(), HANG, refused())
    (said,) = caplog.messages
    assert said.startswith("i_1: the clock was not set and may be behind: the guest")
    assert re.search(r"its clock is 70\.\d s behind; trying each tick$", said)
    guest.replies[:] = [refused()]
    asyncio.run(guest.runtime.set_clocks())
    assert len(caplog.messages) == 1 and guest.runtime.unclocked == {"i_1"}
    guest.replies[:] = [SET]
    asyncio.run(guest.runtime.set_clocks())
    assert guest.replies == [] and not guest.runtime.unclocked
    asyncio.run(guest.runtime.set_clocks())


def test_a_new_hostboxd_tries_the_clock_of_each_guest_it_finds_ready(
    guest, monkeypatch
):
    ready(guest, STATS, refused(), refused(), refused())
    again = FirecrackerRuntime(
        "ours", guest.runtime.root, "/usr/bin/true", "/usr/bin/true"
    )
    assert again.unclocked == {"i_1"}
    monkeypatch.setattr(again, "_connect", guest.runtime._connect)
    monkeypatch.setattr(again, "_alive", lambda vm: True)
    guest.replies[:] = [SET]
    asyncio.run(again.set_clocks())
    assert guest.replies == [] and not again.unclocked


def test_the_ready_record_is_written_off_the_event_loop(guest, monkeypatch):
    written, write = [], firecracker.durable.write

    def noted(path, data, mode=0o600):
        written.append(threading.get_ident())
        write(path, data, mode)

    monkeypatch.setattr(firecracker.durable, "write", noted)
    ready(guest, STATS, CLOSE)
    assert written and threading.get_ident() not in written


def restore(guest, *replies, found=False):
    """From a paused guest a crashed hostboxd `found`, or from a load now."""
    guest.replies[:], paused = replies, replace(guest.vm, phase="paused")

    async def start(spec):
        guest.calls.append("load")
        return paused

    guest.runtime._start = start
    guest.runtime._read = lambda _: paused if found else None
    net = base.NoNetwork()
    spec = base.InstanceSpec("i_1", "m_1", "ours", "run", "d", 1, 256, net, {}, True)
    return asyncio.run(guest.runtime.ensure_instance(spec)).phase


@pytest.mark.parametrize("found", [False, True], ids=["load", "paused"])
def test_every_restore_reseeds_after_the_clock_and_before_ready(guest, found):
    assert restore(guest, STATS, SET, SEEDED, found=found) == "ready"
    assert [kind for kind, _ in guest.sent] == [wire.STATS, wire.CLOCK, wire.RESEED]
    assert len(guest.sent[2][1]) == 64 and ("load" in guest.calls) is not found
    resumed = ("PATCH", "/vm", {"state": "Resumed"})
    assert guest.calls.index("unlink") < guest.calls.index(resumed)
    restore(guest, STATS, SET, SEEDED)
    assert guest.sent[2][1] != guest.sent[5][1]


def test_a_boot_sends_no_reseed(guest):
    ready(guest, STATS, SET)
    assert [kind for kind, _ in guest.sent] == [wire.STATS, wire.CLOCK]


def test_a_reseed_that_breaks_off_is_tried_again(guest):
    broken = wire.frame(wire.RESEEDED, b"xx")
    assert restore(guest, STATS, SET, broken, SEEDED) == "ready"


def test_a_refused_reseed_leaves_the_restore_starting(guest):
    with pytest.raises(base.RuntimeUnavailable) as raised:
        restore(guest, STATS, SET, *[REFUSED] * firecracker.RESEED_TRIES)
    assert str(raised.value) == (
        "i_1: the guest's random pool was not reseeded: "
        f"the guest's kernel refused it: {os.strerror(errno.EPERM)}"
    )
    assert guest.replies == [] and not guest.runtime._record("i_1").exists()


def test_an_agent_without_the_reseed_frame_resumes_its_own_image(guest, caplog):
    assert restore(guest, STATS, SET, CLOSE) == "ready"
    assert caplog.messages == [f"i_1: {firecracker.OLD_SEED}"]


def test_an_old_agent_is_kept_by_what_it_lacks_until_its_record_goes(
    guest, tmp_path, monkeypatch
):
    ready(guest, STATS, CLOSE)
    assert guest.runtime.old_agents == {"i_1": ("clock",)}
    assert restore(guest, STATS, CLOSE, CLOSE) == "ready"
    assert guest.runtime.old_agents == {"i_1": ("clock", "reseed")}
    again = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    assert again.old_agents == {"i_1": ("clock", "reseed")}
    for name in ("_owns", "_give_back", "_unlock"):
        monkeypatch.setattr(again, name, lambda *_: False)
    again._reclaim(again._read("i_1"))
    assert again.old_agents == {} and again._read("i_1") is None


def test_a_new_agent_is_no_old_agent(guest):
    assert restore(guest, STATS, SET, SEEDED) == "ready"
    assert guest.runtime.old_agents == {}
