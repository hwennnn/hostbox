import asyncio
import re
import struct
import time
from types import SimpleNamespace

import pytest

from hostbox.runtime import agent_client as wire
from hostbox.runtime import firecracker
from hostbox.runtime.firecracker import FirecrackerRuntime, _Vm

STATS = wire.frame(wire.STATS_RESULT, struct.pack(">5q", 0, 1, 2, 1, 0))
SET = wire.frame(wire.CLOCK_SET)
CLOSE, HANG = b"", b"hang"


@pytest.fixture
def guest(tmp_path, monkeypatch):
    """Each connection to the guest answers with the next of `guest.replies`."""
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    replies = []

    async def connect(vm):
        reader, reply = asyncio.StreamReader(), replies.pop(0)
        if reply != HANG:
            reader.feed_data(reply)
            reader.feed_eof()
        return reader, SimpleNamespace(write=len, close=lambda: None)

    monkeypatch.setattr(runtime, "_connect", connect)
    monkeypatch.setattr(runtime, "_alive", lambda vm: True)
    monkeypatch.setattr(firecracker, "CLOCK_SECONDS", 0.05)
    vm = _Vm("i_1", "m_1", 1000, "run", {}, "2026-11-14T00:00:00+00:00", "booting", 256)
    return SimpleNamespace(runtime=runtime, replies=replies, vm=vm)


def ready(guest, *replies):
    guest.replies[:] = replies
    vm = asyncio.run(guest.runtime._wait_ready(guest.vm, trust=False))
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
