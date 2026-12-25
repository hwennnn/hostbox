"""On Docker the policy reaches the running proxy on its stdin, through the engine's
attach, so a send starts no process in the proxy."""

import asyncio
import io
import json
import os
from unittest.mock import Mock

import pytest

from hostbox.egress import control
from hostbox.egress import docker as egress
from hostbox.egress.proxy import Proxy
from hostbox.runtime import base
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, DockerRuntime
from tests.runtime.proxy_stdin import attached

PROXY = f"{egress.NAME}-ours"
LABELS = {INSTALL: "ours", INSTANCE: "i-a", MACHINE: "m-a",
          egress.HOSTS: json.dumps(["a.example"])}  # fmt: skip
NETWORK = egress.network_body("hostbox-m-a", 0, LABELS) | {"Id": "n"}
PAIR = egress.placed(NETWORK)
SECRET = {"placeholder": "p", "hosts": ["a.example"], "header": "X-Key",
          "value": "s3cr3t"}  # fmt: skip


class Engine:
    def __init__(self):
        self.calls, self.proxy = [], Proxy()

    async def request(self, method, path, body=None, attach=False, **options):
        self.calls.append((method, path))
        if path.startswith("/networks?"):
            return 200, [NETWORK]
        if path == f"/containers/{PROXY}/attach?stream=1&stdin=1&stdout=1":
            assert attach
            return attached(self.proxy)
        assert path == f"/containers/{PROXY}/json", (method, path)
        state = {"Running": True, "StartedAt": "2026-01-01T00:00:00Z"}
        return 200, {"Id": "p", "State": state, "Config": {"Image": egress.tag()}}


def runtime(engine: Engine) -> DockerRuntime:
    return DockerRuntime("ours", Mock(request=engine.request))


def test_a_send_reaches_the_running_proxy_with_no_exec():
    engine = Engine()
    found = runtime(engine)
    asyncio.run(found._send_policy())
    assert engine.proxy.policy[PAIR][1:3] == ("m-a", {"a.example"})
    assert not [call for call in engine.calls if "/exec" in call[1]]
    assert found.sent[0] == "2026-01-01T00:00:00Z"


def test_a_proxy_that_answers_no_ok_fails_the_send():
    engine = Engine()
    found = runtime(engine)
    engine.proxy.set_policy = Mock(side_effect=ValueError("no"))
    with pytest.raises(base.RuntimeUnavailable, match="took no policy"):
        asyncio.run(found._send_policy())


def test_an_answer_to_another_send_is_not_taken_for_this_one():
    async def main():
        reader = asyncio.StreamReader()
        for said in (b'{"error": "ValueError"}\n{"id": "x", "ok": true}\n',
                     b'{"id": "mine", "ok"', b': true}\n'):  # fmt: skip
            reader.feed_data(b"\1\0\0\0" + len(said).to_bytes(4, "big") + said)
        reader.feed_eof()
        from hostbox.runtime.docker import proxy_said

        return await proxy_said(reader, "mine")

    assert asyncio.run(main()) == {"id": "mine", "ok": True}


def test_the_proxy_takes_each_whole_line_and_never_prints_what_it_was_sent():
    """A line a send cut short is answered with an error and changes nothing, and
    the next send's leading line break keeps it from the next policy."""
    proxy, out = Proxy(), io.BytesIO()
    entry = {"local": PAIR[0], "peer": PAIR[1], "machine": "m-a",
             "hosts": ["a.example"], "secrets": [SECRET]}  # fmt: skip
    whole = egress.asked(json.dumps([entry]).encode(), "t1")
    read, write = os.pipe()
    os.write(write, whole[: len(whole) // 2] + egress.asked(b"[]", "t0") + whole)
    os.close(write)

    async def main():
        with open(read, "rb") as given:
            loop = asyncio.get_running_loop()
            thread = control.reading(proxy, loop, given, out)
            await asyncio.to_thread(thread.join)
            await asyncio.sleep(0)

    asyncio.run(main())
    said = [json.loads(line) for line in out.getvalue().splitlines()]
    assert said == [{"error": "JSONDecodeError"}, {"id": "t0", "ok": True},
                    {"id": "t1", "ok": True}]  # fmt: skip
    assert proxy.policy[PAIR][1] == "m-a"
    assert b"s3cr3t" not in out.getvalue()


def test_the_proxy_container_keeps_its_stdin_open_for_the_attach():
    assert egress.create_body("ours", "img")["OpenStdin"] is True


def test_an_older_proxy_left_with_no_machine_network_is_removed():
    """An older release's proxy has no stdin to take a policy on."""
    calls = []

    async def request(method, path, body=None, **options):
        calls.append((method, path))
        if path.startswith("/networks?"):
            return 200, []
        state = {"Running": True, "StartedAt": "t"}
        return 200, {"Id": "p", "State": state, "Config": {"Image": "older"}}

    asyncio.run(DockerRuntime("ours", Mock(request=request))._egress())
    assert ("DELETE", f"/containers/{PROXY}?force=1") in calls
