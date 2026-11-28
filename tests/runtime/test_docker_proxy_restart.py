"""A proxy the engine restarts, with hostboxd left running, is sent its policy again
within the bound, and refuses every host until then."""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.egress import docker as egress
from hostbox.egress.proxy import NO, Proxy
from hostbox.runtime import docker
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, DockerRuntime

PROXY, OUT, UID = f"{egress.NAME}-ours", egress.out_body("ours")["Name"], 200003
BOUND = 3  # seconds, as runtime.md states it
LABELS = {INSTALL: "ours", INSTANCE: "i-a", MACHINE: "m-a",
          egress.HOSTS: json.dumps(["a.example", "b.example"])}  # fmt: skip
NETWORK = egress.network_body("hostbox-m-a", 0, LABELS) | {"Id": "hostbox-m-a"}
LOCAL, PEER = egress.placed(NETWORK)


class Engine:
    """One machine network and a proxy that is a real Proxy object. A restart puts a
    new one in its place, holding nothing, as the engine's restart policy does."""

    def __init__(self):
        self.proxy, self.started, self.taken = Proxy(), datetime.now(UTC), []
        self.networks, self.events = [NETWORK], asyncio.StreamReader()

    def restart(self, report: bool = True) -> None:
        now = max(datetime.now(UTC), self.started + timedelta(microseconds=1))
        self.proxy, self.started = Proxy(), now
        if report:
            self.events.feed_data(b'{"status": "start"}\n')

    def lose_events(self) -> None:
        self.events.feed_eof()
        self.events = asyncio.StreamReader()

    async def request(self, method, path, body=None, stream=False, **options):
        if path.startswith("/events?"):
            assert stream
            return self.events, Mock()
        bare = path.split("?")[0]
        if bare == "/networks":
            return 200, self.networks
        if bare == f"/networks/{OUT}":
            return 200, {}
        if bare.startswith("/exec/"):
            return 200, {"ExitCode": 0}
        assert bare == f"/containers/{PROXY}/json", (method, path)
        joined = {OUT: {"IPAddress": "o"}, "hostbox-m-a": {"IPAddress": LOCAL}}
        return 200, {
            "Id": "p", "NetworkSettings": {"Networks": joined},
            "Config": {"Image": egress.tag(), "User": f"{UID}:{UID}"},
            "State": {"Running": True, "StartedAt": self.started.isoformat()},
        }  # fmt: skip

    def runtime(self, allowed) -> DockerRuntime:
        found = DockerRuntime("ours", Mock(request=self.request), allowed=allowed)
        found.proxy_uid, engine = UID, self

        async def start(container, argv, user, stdin=False):
            reader, sent, proxy = asyncio.StreamReader(), [], engine.proxy
            reader.feed_eof()

            def eof():
                given = json.loads(b"".join(sent))
                engine.taken.append(given)
                proxy.set_policy(given)

            return "e", reader, Mock(write=sent.append, write_eof=eof)

        found._start = start
        return found


def hosts(proxy: Proxy) -> set[str] | None:
    entry = proxy.policy.get((LOCAL, PEER))
    return entry and entry[2]


async def answer(proxy: Proxy, host: str) -> bytes:
    """What the proxy says to the guest's CONNECT, up to its first reply."""
    reader, said = asyncio.StreamReader(), []
    reader.feed_data(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
    reader.feed_eof()
    places = {"sockname": (LOCAL, 3128), "peername": (PEER, 40000)}
    writer = Mock(get_extra_info=places.get, write=said.append, drain=AsyncMock())
    await proxy.handle(reader, writer)
    return b"".join(said)


async def held(engine: Engine, want: set[str]) -> float:
    begun = time.monotonic()
    while hosts(engine.proxy) != want:
        assert time.monotonic() - begun < 2 * BOUND, hosts(engine.proxy)
        await asyncio.sleep(0.01)
    return time.monotonic() - begun


def run(scenario):
    async def main():
        engine, now = Engine(), {"m-a": ["a.example", "b.example"]}
        runtime = engine.runtime(lambda: dict(now))
        watching = asyncio.create_task(runtime.keep_policy(again=0.2))
        try:
            await held(engine, {"a.example", "b.example"})
            await scenario(engine, now, runtime)
        finally:
            watching.cancel()

    asyncio.run(main())


def test_a_restarted_proxy_refuses_until_it_is_sent_its_policy_within_the_bound():
    async def scenario(engine, now, runtime):
        for _ in range(3):
            engine.restart()
            assert await answer(engine.proxy, "a.example") == NO
            assert await held(engine, {"a.example", "b.example"}) < BOUND

    run(scenario)


def test_each_send_to_a_restarted_proxy_logs_one_line_with_its_start(caplog):
    caplog.set_level(logging.INFO)

    async def scenario(engine, now, runtime):
        caplog.clear()
        for _ in range(2):
            engine.restart()
            await held(engine, {"a.example", "b.example"})
            await runtime._egress()
        sent = [r for r in caplog.records if r.module == "docker"]
        assert len(sent) == 2, caplog.messages
        said, at = sent[-1].getMessage(), engine.started.isoformat()
        assert "its policy, 1 machine network(s), " in said
        assert f" s after it started at {at}, on try 1" in said

    run(scenario)


def removed(engine: Engine, since: int) -> bool:
    return all("a.example" not in json.dumps(given) for given in engine.taken[since:])


def test_a_restarted_proxy_is_sent_the_hosts_as_they_are_now_and_no_older():
    async def scenario(engine, now, runtime):
        now["m-a"] = ["b.example"]
        engine.restart()
        await held(engine, {"b.example"})
        await runtime._egress()  # the narrowing's own send, after the restart's
        assert hosts(engine.proxy) == {"b.example"} and removed(engine, 1)
        engine.networks, sends = [], len(engine.taken)
        engine.restart()
        async with asyncio.timeout(BOUND):
            while len(engine.taken) == sends:
                await asyncio.sleep(0.01)
        assert hosts(engine.proxy) is None
        assert removed(engine, 1) and engine.taken[-1] == []

    run(scenario)


def test_a_start_missed_while_the_engine_was_away_is_sent_on_coming_back():
    async def scenario(engine, now, runtime):
        engine.lose_events()
        engine.restart(report=False)
        assert await answer(engine.proxy, "a.example") == NO
        assert await held(engine, {"a.example", "b.example"}) < BOUND

    run(scenario)


def test_a_send_begun_before_a_narrowing_carries_the_hosts_as_they_are_when_it_goes():
    async def scenario(engine, now, runtime):
        entered, resume, start = asyncio.Event(), asyncio.Event(), runtime._start

        async def paused(*args, **kwargs):
            entered.set()
            await resume.wait()
            return await start(*args, **kwargs)

        runtime._start = paused
        engine.restart()
        await entered.wait()
        now["m-a"], sends = ["b.example"], len(engine.taken)
        narrowing = asyncio.create_task(runtime._egress())
        resume.set()
        await narrowing
        assert hosts(engine.proxy) == {"b.example"}
        assert removed(engine, sends)

    run(scenario)


def test_a_send_tried_again_reads_the_hosts_again():
    async def scenario(engine, now, runtime):
        async def refused_once(method, path, *args, **options):
            if path.startswith("/exec/") and now["m-a"] != ["b.example"]:
                now["m-a"], refused[0] = ["b.example"], len(engine.taken)
                return 200, {"ExitCode": 1}
            return await engine.request(method, path, *args, **options)

        refused, runtime.engine.request = [0], refused_once
        engine.restart()
        await held(engine, {"b.example"})
        assert removed(engine, refused[0])

    run(scenario)


def test_a_send_the_engine_never_ends_is_given_up_and_the_next_goes(monkeypatch):
    """A send holds the one lock every sender waits for, so a helper that never
    ends its answer must not hold a narrowing or a delete behind it."""
    monkeypatch.setattr(docker, "POLICY_SECONDS", 0.2)

    async def scenario(engine, now, runtime):
        start, stalled = runtime._start, Mock()

        async def never_ends(*args, **kwargs):
            runtime._start = start
            return "e", asyncio.StreamReader(), stalled

        runtime._start, now["m-a"] = never_ends, ["b.example"]
        async with asyncio.timeout(BOUND):
            with pytest.raises(RuntimeUnavailable, match="took no policy"):
                await runtime._egress()
            await runtime._egress()
        assert hosts(engine.proxy) == {"b.example"}
        stalled.close.assert_called_once()

    run(scenario)


@pytest.mark.parametrize("started", ["2026-11-27T12:34:56", "soon", None, 7])
def test_a_start_time_the_log_line_cannot_read_never_raises(started):
    from hostbox.runtime import docker

    assert docker._since(started) == "a time not known"
