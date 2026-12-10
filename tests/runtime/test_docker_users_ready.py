"""A guest on Docker is ready only once process 1 has written its users into /run,
which `/etc/passwd` and `/etc/group` link to, as it shows by making /run/hostbox.
One exec as `init` asks, and nothing on the host looks inside the guest's root."""

import asyncio
import copy
import time
from unittest.mock import AsyncMock, Mock

import pytest

from hostbox.runtime import base, docker
from hostbox.runtime.docker import DockerRuntime

SPEC = base.InstanceSpec(
    "i-a", "m-a", "ours", "run-1", "sha256:b", 1, 256, base.NoNetwork(), {}, False
)
GUEST = {
    "Id": "c",
    "Config": {"Env": [], "Labels": {
        docker.INSTALL: "ours", docker.INSTANCE: "i-a", docker.MACHINE: "m-a",
        docker.UID: "201000",
    }},
    "HostConfig": {"NetworkMode": "none"},
    "State": {"Status": "running", "Running": True, "Pid": 4242, "OOMKilled": False,
              "ExitCode": 0, "StartedAt": "2026-12-10T00:00:00.000000Z"},
}  # fmt: skip


def guest(name):
    made = copy.deepcopy(GUEST) | {"Id": name}
    made["Config"]["Labels"][docker.INSTANCE] = f"i-{name}"
    return made


def engine(guests, answer):
    """answer(container) is the exit code of its exec, None for one that never ends,
    or an awaitable that gives the exit code."""
    stand_in, execs, codes = AsyncMock(), [], {}

    async def request(method, path, body=None, attach=False, timeout=None):
        name = path.split("/")[2]
        if path == "/containers/hostbox-m-a/json":
            return 200, guests["c"]
        if path == f"/containers/{name}/json" and name in guests:
            return 200, guests[name]
        if path == "/containers/hostbox-egress-ours/json":
            return 404, {}
        if path == f"/containers/{name}/exec":
            execs.append((name, body))
            return 201, {"Id": name}
        if attach:
            reader, said = asyncio.StreamReader(), answer(name)
            if said is not None:
                codes[name] = await said if asyncio.iscoroutine(said) else said
                reader.feed_eof()
            return reader, Mock()
        if path == f"/exec/{name}/json":
            return 200, {"ExitCode": codes[name], "Running": False}
        raise AssertionError(f"{method} {path}")

    stand_in.request.side_effect = request
    return stand_in, execs


def test_a_launch_ends_only_once_process_1_has_written_the_users():
    async def held():
        written = asyncio.Event()

        async def settles():
            await written.wait()
            return 0

        stand_in, execs = engine({"c": GUEST}, lambda name: settles())
        runtime = DockerRuntime("ours", stand_in)
        launch = asyncio.create_task(runtime.ensure_instance(SPEC))
        await asyncio.sleep(0.3)
        assert not launch.done(), "the launch ended before process 1 wrote the users"
        written.set()
        return (await asyncio.wait_for(launch, 2)).phase, execs

    phase, execs = asyncio.run(held())
    assert phase == "ready"
    [(_, body)] = execs  # one exec a create
    assert body["User"] == "201001:201001"
    assert body["Cmd"] == [*base.SHELL, docker.USERS_WRITTEN]


def test_a_guest_with_a_secret_asks_once_with_its_bundle():
    """Its bundle's write waits for the same folder, so a create sends no second
    exec, and a bundle written means the users are."""
    secret = copy.deepcopy(GUEST)
    secret["Config"]["Env"] = [f"{docker.TRUST[0]}={docker.BUNDLE}"]
    stand_in, execs = engine({"c": secret}, lambda name: 0)
    runtime = DockerRuntime("ours", stand_in)
    runtime.ca = {"cert": "pem"}
    assert asyncio.run(runtime.ensure_instance(SPEC)).phase == "ready"
    assert [body["Cmd"] for _, body in execs] == [[*base.SHELL, docker.WRITE_BUNDLE]]
    assert docker.WRITE_BUNDLE.startswith(docker.USERS_WRITTEN)


@pytest.mark.parametrize("code", [1, None])  # it fails; it never ends
def test_a_guest_whose_users_are_never_written_is_not_ready(monkeypatch, code):
    monkeypatch.setattr(docker, "USERS_SECONDS", 0.2)  # one deadline over the exec
    stand_in, _ = engine({"c": GUEST}, lambda name: code)

    async def launch():
        began = time.monotonic()
        with pytest.raises(base.RuntimeUnavailable, match="wrote no users"):
            await DockerRuntime("ours", stand_in).ensure_instance(SPEC)
        return time.monotonic() - began

    assert asyncio.run(asyncio.wait_for(launch(), 5)) < 1


def listing(runtime, names):
    runtime._list = AsyncMock(side_effect=lambda kind, *_: (
        [{"Id": n} for n in names] if kind == "containers/json" else []
    ))


def test_a_listing_asks_until_the_users_are_written_then_not_again():
    written = [1]
    stand_in, execs = engine({"c": GUEST}, lambda name: written[0])
    runtime = DockerRuntime("ours", stand_in)
    listing(runtime, ["c"])

    async def phases(times):
        return [(await runtime.list_instances())[0].phase for _ in range(times)]

    assert asyncio.run(phases(2)) == ["starting", "starting"]
    written[0] = 0
    assert asyncio.run(phases(3)) == ["ready"] * 3
    assert len(execs) == 3  # an exec a tick until seen, then none
    assert execs[0][1]["Cmd"] == [*base.SHELL, docker.USERS_THERE]
    restarted = copy.deepcopy(GUEST)
    restarted["State"]["StartedAt"] = "2026-12-10T00:00:09.000000Z"  # /run is new
    stand_in, execs = engine({"c": restarted}, lambda name: 1)
    runtime.engine = stand_in
    assert asyncio.run(phases(1)) == ["starting"] and len(execs) == 1
    listing(runtime, [])
    asyncio.run(runtime.list_instances())
    assert "c" not in runtime.users_seen  # a container no longer listed is forgotten


def test_stalled_guests_hold_a_listing_once_for_their_own_deadline():
    guests = {name: guest(name) for name in ("s1", "s2", "s3", "ok")}
    stand_in, _ = engine(guests, lambda name: 0 if name == "ok" else None)
    runtime = DockerRuntime("ours", stand_in)
    listing(runtime, list(guests))

    async def timed():
        began = time.monotonic()
        listed = await asyncio.wait_for(runtime.list_instances(), 10)
        return time.monotonic() - began, {x.instance_id: x.phase for x in listed}

    took, phases = asyncio.run(timed())
    assert phases == {"i-s1": "starting", "i-s2": "starting", "i-s3": "starting",
                      "i-ok": "ready"}  # fmt: skip
    assert docker.LISTED_USERS_SECONDS - 0.1 < took < docker.LISTED_USERS_SECONDS + 1


def test_an_exec_whose_stream_dropped_is_no_answer_and_is_asked_again(monkeypatch):
    """A stream can end with the command still running in the guest: that is not
    the users written, and the next look asks again."""
    monkeypatch.setattr(docker.asyncio, "sleep", AsyncMock())

    async def dropped():
        stand_in, execs = engine({"c": GUEST}, lambda name: 0)
        plain = stand_in.request.side_effect

        async def request(method, path, body=None, attach=False, timeout=None):
            if path.startswith("/exec/") and not attach and len(execs) == 1:
                return 200, {"ExitCode": None, "Running": True}
            return await plain(method, path, body, attach, timeout)

        stand_in.request.side_effect = request
        runtime = DockerRuntime("ours", stand_in)
        with pytest.raises(base.RuntimeUnavailable, match="wrote no users"):
            await runtime._users_written(GUEST, docker.USERS_WRITTEN)
        assert GUEST["Id"] not in runtime.users_seen
        await runtime._users_written(GUEST, docker.USERS_WRITTEN)
        assert len(execs) == 2 and GUEST["Id"] in runtime.users_seen

    asyncio.run(dropped())
