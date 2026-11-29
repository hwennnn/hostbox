import asyncio
import json
from functools import partial

import pytest
import weaken

from hostbox.runtime import base, docker, docker_socket


@pytest.mark.parametrize("kind", [weaken.Weakened, weaken.ExecsAsRoot])
def test_a_weakened_engine_reaches_the_engine_without_the_field(kind, monkeypatch):
    """The Docker runtime makes its engine with no argument, as the control's
    hostboxd does through the partial."""
    sent = []

    class Writer:
        def write(self, data):
            sent.append(data)

        def close(self):
            pass

    class Reader:
        async def read(self):
            return b'HTTP/1.0 201 Created\r\n\r\n{"Id": "c"}'

    async def connect(path):
        sent.append(path)
        return Reader(), Writer()

    monkeypatch.setattr(asyncio, "open_unix_connection", connect)
    monkeypatch.setattr(docker_socket, "find_docker_socket", lambda: "/engine.sock")
    engine = partial(kind, weaken.CHANGES["pids"])()
    body = {"HostConfig": {"PidsLimit": 512, "Memory": 1}}
    said = asyncio.run(engine.request("POST", "/containers/create", body))
    assert said == (201, {"Id": "c"})
    assert sent[0] == "/engine.sock"
    head, _, payload = sent[1].partition(b"\r\n\r\n")
    assert json.loads(payload) == {"HostConfig": {"Memory": 1}}
    assert body["HostConfig"]["PidsLimit"] == 512


def test_the_declared_control_drops_a_machine_s_covers_and_nothing_else():
    spec = base.InstanceSpec("i", "m", "ours", "r", "sha256:d", 1, 512, None, {}, False)
    made = docker.create_body(spec, 200000, declared=["/spill"])
    weaken.CHANGES["declared"](made)
    own = {"/tmp", "/run", "/run/hostbox-desktop", "/dev/shm"}
    assert set(made["HostConfig"]["Tmpfs"]) == own
    assert made["Healthcheck"] == docker.UNCHECKED
    copy = docker.copy_body("i", "a", "b", "ours", None, (1, 2), declared=["/spill"])
    weaken.CHANGES["declared"](copy)
    assert set(copy["HostConfig"]["Tmpfs"]) == {"/spill"}
