import asyncio
import json
import shutil
import tempfile
from unittest.mock import AsyncMock, Mock, patch

import pytest

from hostbox.domain.capabilities import Capabilities
from hostbox.runtime import base, docker_socket, firecracker
from hostbox.runtime.docker import INSTALL, INSTANCE, MACHINE, UID, DockerRuntime
from hostbox.runtime.fake import FakeRuntime
from hostbox.runtime.firecracker import FirecrackerRuntime

SPEC = base.ExecSpec(["true"], "/", {}, None, "agent", 10)
SUMMARY = {"Id": "g", "Labels": {INSTALL: "ours", INSTANCE: "i-a", MACHINE: "m-a",
                                 UID: "201000"}}  # fmt: skip


def test_the_fake_says_an_exec_on_a_lost_instance_was_not_sent():
    runtime = FakeRuntime(Capabilities(True, False, False, False, 0), "ours")
    with pytest.raises(base.NotSent):
        asyncio.run(runtime.exec("i-a", SPEC))


class Engine:
    def __init__(self, fails_at):
        self.fails_at = fails_at

    async def request(self, method, path, body=None, **options):
        if self.fails_at in path:
            if self.fails_at == "/exec":
                return 409, {"message": "container g is not running"}
            raise base.RuntimeUnavailable(f"{method} {path}: no such socket")
        if path.startswith("/containers/json"):
            return 200, [SUMMARY]
        return 201, {"Id": "e"}


@pytest.mark.parametrize("fails_at", ["/containers/json", "/exec"])
def test_docker_says_a_failure_before_the_exec_starts_was_not_sent(fails_at):
    runtime = DockerRuntime("ours", Mock(request=Engine(fails_at).request))
    with pytest.raises(base.NotSent):
        asyncio.run(runtime.exec("i-a", SPEC))


def test_docker_keeps_a_failed_start_as_may_have_run():
    runtime = DockerRuntime("ours", Mock(request=Engine("/start").request))
    with pytest.raises(base.RuntimeUnavailable) as raised:
        asyncio.run(runtime.exec("i-a", SPEC))
    assert not isinstance(raised.value, base.NotSent)


def test_firecracker_says_an_exec_it_could_not_connect_for_was_not_sent(
    tmp_path, monkeypatch
):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    with pytest.raises(base.NotSent):
        asyncio.run(runtime.exec("i-a", SPEC))
    monkeypatch.setattr(runtime, "_ready", lambda instance_id: Mock(env={}))
    monkeypatch.setattr(runtime, "_jail", lambda vm: tmp_path / "no-jail")
    monkeypatch.setattr(firecracker, "CONNECT_SECONDS", 1)
    with pytest.raises(base.NotSent):
        asyncio.run(runtime.exec("i-a", SPEC))


async def engine_that_goes(answer_start, answer_create=True):
    """A Docker socket that makes the exec, then is gone or hangs up on the start;
    or hangs up on the create without a word."""
    folder = tempfile.mkdtemp(dir="/tmp")
    path = f"{folder}/docker.sock"

    async def reply(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        if b"/exec " in head and answer_create:
            writer.write(b'HTTP/1.0 201 Created\r\n\r\n{"Id":"e"}')
            if not answer_start:
                server.close()
        writer.close()

    server = await asyncio.start_unix_server(reply, path)
    runtime = DockerRuntime("ours", docker_socket.Engine())
    runtime._summary = AsyncMock(return_value=SUMMARY)
    try:
        with patch.object(docker_socket, "find_docker_socket", return_value=path):
            await runtime.exec("i-a", SPEC)
    finally:
        server.close()
        shutil.rmtree(folder)


def test_docker_says_a_start_it_could_not_connect_for_was_not_sent():
    with pytest.raises(base.NotSent):
        asyncio.run(engine_that_goes(answer_start=False))


def test_docker_keeps_a_start_cut_off_after_sending_as_may_have_run():
    with pytest.raises(base.RuntimeUnavailable) as raised:
        asyncio.run(engine_that_goes(answer_start=True))
    assert not isinstance(raised.value, base.NotSent)


def test_docker_says_a_create_hung_up_on_without_an_answer_was_not_sent():
    with pytest.raises(base.NotSent):
        asyncio.run(engine_that_goes(answer_start=True, answer_create=False))


@pytest.mark.parametrize("body", [{"message": "engine refused"}, {"message": None}, {}])
def test_engine_error_keeps_request_context_and_a_separate_reason(body, monkeypatch):
    raw = b"HTTP/1.0 500 Internal Server Error\r\n\r\n" + json.dumps(body).encode()
    monkeypatch.setattr(docker_socket, "find_docker_socket", lambda: "fake")
    monkeypatch.setattr(asyncio, "open_unix_connection", AsyncMock(
        return_value=(Mock(read=AsyncMock(return_value=raw)), Mock()),
    ))
    with pytest.raises(base.RuntimeUnavailable) as raised:
        asyncio.run(docker_socket.Engine().request("POST", "/containers/create"))
    reason = body.get("message") or "HTTP 500"
    assert raised.value.reason == reason
    assert str(raised.value) == f"POST /containers/create: {reason}"
