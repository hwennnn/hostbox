import asyncio
import errno
import json
import os
import re
import struct
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from hostbox.engine import orphans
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
    record = json.loads(guest.runtime._record("i_1").read_text())
    assert guest.replies == [] and firecracker.PHASES[record["phase"]] == "starting"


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


def anew(guest):
    return FirecrackerRuntime("ours", guest.runtime.root, *["/usr/bin/true"] * 2)


def stopped(guest, monkeypatch, vm):
    for name in ("_owns", "_give_back", "_unlock"):
        monkeypatch.setattr(guest.runtime, name, lambda *_: False)
    guest.runtime._reclaim(vm)


def test_what_an_old_agent_lacks_ends_with_an_instance_on_another_root(
    guest, monkeypatch
):
    guest.vm = replace(guest.vm, root="base-aaaa.ext4")
    assert restore(guest, STATS, SET, CLOSE) == "ready"
    stopped(guest, monkeypatch, guest.vm)
    guest.vm = replace(guest.vm, instance_id="i_2", root="base-bbbb.ext4")
    ready(guest, STATS, SET)
    assert guest.runtime.old_agents == {}
    stopped(guest, monkeypatch, guest.vm)
    guest.vm = replace(guest.vm, instance_id="i_3", root="base-aaaa.ext4")
    ready(guest, STATS, SET)
    assert guest.runtime.old_agents == {}


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "unknown"])
def test_an_older_releases_record_gets_the_root_its_jail_links(
    guest, monkeypatch, linked
):
    runtime, named = guest.runtime, "base-aaaa.ext4" if linked else ""
    runtime.templates.mkdir()
    (runtime.templates / "base-aaaa.ext4").write_bytes(b"root")
    (jail := runtime._jail(guest.vm)).mkdir(parents=True)
    if linked:
        os.link(runtime.templates / "base-aaaa.ext4", jail / "rootfs")
    older = {"instance_id": "i_1", "machine_id": "m_1", "uid": 1000, "run": "run",
             "env": {}, "started_at": "2026-11-14T00:00:00+00:00", "phase": "paused",
             "mem_mib": 256, "net": None, "hosts": [], "secrets": {}}  # fmt: skip
    runtime._record("i_1").write_text(json.dumps(older))
    guest.vm = runtime._read("i_1")
    assert anew(guest)._read("i_1").root == named
    assert restore(guest, STATS, SET, CLOSE, found=True) == "ready"
    kept = json.loads((runtime.agents / "m_1.json").read_text())
    assert kept == {"root": named, "lacks": ["reseed"]}
    assert anew(guest).old_agents == {"i_1": ("reseed",)}
    stopped(guest, monkeypatch, guest.vm)
    guest.vm = replace(guest.vm, instance_id="i_2", root="base-aaaa.ext4")
    ready(guest, STATS, SET)
    assert runtime.old_agents == ({"i_2": ("reseed",)} if linked else {})


def test_a_lack_a_tick_learns_is_kept_until_the_machines_disk_goes(
    guest, monkeypatch
):
    guest.vm = replace(guest.vm, root="base-aaaa.ext4")
    ready(guest, STATS, *[HANG] * firecracker.CLOCK_TRIES)
    guest.replies[:] = [CLOSE]
    asyncio.run(guest.runtime.set_clocks())
    assert anew(guest).old_agents == {"i_1": ("clock",)}
    stopped(guest, monkeypatch, guest.vm)
    guest.vm = replace(guest.vm, instance_id="i_2")
    ready(guest, STATS, SET)
    assert guest.runtime.old_agents == {"i_2": ("clock",)}
    stopped(guest, monkeypatch, guest.vm)
    asyncio.run(guest.runtime.remove_disk("m_1"))
    guest.vm = replace(guest.vm, instance_id="i_3")
    ready(guest, STATS, SET)
    assert guest.runtime.old_agents == {}


KILLED = wire.frame(wire.KILLED, bytes([137, 9, 0]))


def end_orphan(guest, *replies):
    guest.replies[:] = replies
    guest.runtime._save(replace(guest.vm, phase="ready"))
    return asyncio.run(guest.runtime.end_orphan("i_1", "ex_1"))


def test_an_orphan_ends_on_the_agents_word_with_its_exit(guest):
    assert end_orphan(guest, KILLED) == 137
    assert guest.sent == [(wire.KILL_TOKEN, b"ex_1")]


@pytest.mark.parametrize("reply", [wire.frame(wire.KILLED), CLOSE])
def test_none_running_or_an_older_agent_leaves_it_to_the_script(guest, reply):
    assert end_orphan(guest, reply) is None


@pytest.mark.parametrize("reply", [b"\x01", b"\x01\x02", bytes([137, 9, 4])])
def test_a_command_still_running_or_a_bad_answer_keeps_the_record(guest, reply):
    with pytest.raises(base.RuntimeUnavailable):
        end_orphan(guest, wire.frame(wire.KILLED, reply))


def test_the_script_is_sent_only_when_the_agent_does_not_know(guest, monkeypatch):
    sent, done = [], base.ExitStatus(0, None, False, False)

    async def exec(instance_id, spec):
        sent.append(spec.argv)
        return SimpleNamespace(wait=lambda: asyncio.sleep(0, done))

    monkeypatch.setattr(guest.runtime, "exec", exec)
    for reply in (KILLED, CLOSE):
        guest.replies[:] = [reply]
        guest.runtime._save(replace(guest.vm, phase="ready"))
        assert asyncio.run(orphans.ended(guest.runtime, "i_1", "ex_1")) == 137
    assert sent == [base.kill_by_token("ex_1")]
