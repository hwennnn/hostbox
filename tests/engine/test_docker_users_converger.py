"""The converger trusts a listing, so a Docker listing calls a running guest
`ready` only once its process 1 has written its users, as a launch does."""

import asyncio
from unittest.mock import AsyncMock, Mock

from rig import Rig, bounded

from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationState as OpState
from hostbox.domain.types import OperationType as T
from hostbox.runtime import docker

STATE = {"Status": "running", "Running": True, "Pid": 4242, "OOMKilled": False,
         "ExitCode": 0, "StartedAt": "2026-12-10T00:00:00.000000Z"}  # fmt: skip


@bounded
async def test_a_guest_whose_users_are_never_written_never_runs(tmp_path, monkeypatch):
    monkeypatch.setattr(docker, "USERS_SECONDS", 0.05)
    rig, guest, launched, written = Rig(tmp_path / "db"), None, [], [False]

    async def request(method, path, *args, attach=False, **kwargs):
        if path == f"/containers/{runtime.proxy}/json":
            return 404, {}
        if path == "/exec/e/json":  # the exec as init that asks for the users
            return 200, {"ExitCode": 0 if written[0] else 1, "Running": False}
        if guest and method == "GET" and path.endswith("/json"):
            return 200, guest
        if guest and path == "/containers/c/exec":
            return 201, {"Id": "e"}
        if attach:
            reader = asyncio.StreamReader()
            reader.feed_eof()
            return reader, Mock()
        raise AssertionError((method, path))

    engine = AsyncMock()
    engine.request.side_effect = request
    runtime = docker.DockerRuntime(rig.store.meta.install_id, engine)

    async def listing(kind, *args):
        return [{"Id": "c"}] if kind == "containers/json" and guest else []

    runtime._list, fake_launch = listing, rig.runtime.ensure_instance

    async def ensure_instance(spec):  # the fake makes the disk; the engine the rest
        nonlocal guest
        await fake_launch(spec)
        labels = {docker.INSTALL: spec.install_id, docker.MACHINE: spec.machine_id,
                  docker.INSTANCE: spec.instance_id, docker.UID: "201000"}  # fmt: skip
        guest = {"Id": "c", "Config": {"Env": [], "Labels": labels},
                 "HostConfig": {"NetworkMode": "none"}, "State": STATE}  # fmt: skip
        launched.append(spec.instance_id)
        return await runtime.ensure_instance(spec)

    rig.runtime.ensure_instance = ensure_instance
    rig.runtime.list_instances = runtime.list_instances
    rig.ask(T.CREATE)
    ran = lambda: rig.machine().state is S.RUNNING  # noqa: E731
    await rig.until(lambda: len(launched) >= 2 or ran())  # a launch failed, then?
    assert [x.phase for x in await runtime.list_instances()] == ["starting"]
    assert rig.machine().state is not S.RUNNING
    assert rig.operation().state is not OpState.SUCCEEDED
    written[0] = True
    await asyncio.wait_for(rig.converger.settle(), 5)
    assert rig.machine().state is S.RUNNING
    assert rig.operation().state is OpState.SUCCEEDED
    rig.store.close()
