import asyncio
from unittest.mock import Mock

import pytest

from hostbox.runtime import base, docker
from hostbox.runtime.docker import DockerRuntime, _Exec


class Engine:
    """A command that has no token in its environment for its first `starting`
    kills, as when the engine answers the start before runc gives it one."""

    def __init__(self, starting, guest_running=True, pid=None):
        self.starting, self.guest_running, self.passes = starting, guest_running, []
        self.pid = pid

    async def capture(self, container, argv, user):
        self.passes.append((container, argv, user))

    async def request(self, method, path, body=None, **_):
        if path == "/exec/e/json":
            over = len(self.passes) > self.starting
            ended = {"ExitCode": 137 if over else None, "Pid": self.pid}
            ended |= {"ProcessConfig": {"user": "201000"}}
            return 200, {"Running": not over} | ended
        if path.startswith("/containers/json"):
            return 200, [{"Id": "g", "Labels": {}}]
        assert path == "/containers/g/json"
        return 200, {"State": {"Running": self.guest_running}}


def handle_on(engine):
    handle = _Exec.__new__(_Exec)
    handle.runtime = Mock(capture=engine.capture, engine=Mock(request=engine.request))
    handle.container, handle.user, handle.exec_id, handle.token = "g", "agent", "e", "t"
    handle.seen = {}
    return handle


def test_a_kill_that_finds_nothing_looks_again_until_the_engine_says_it_ended():
    engine = Engine(starting=2)
    asyncio.run(handle_on(engine).kill())
    assert engine.passes == [("g", base.kill_by_token("t"), "agent")] * 3


def test_a_kill_raises_when_the_command_runs_on_past_its_deadline(monkeypatch):
    monkeypatch.setattr(docker, "KILL_SECONDS", 0.3)
    engine = Engine(starting=10**6)
    with pytest.raises(base.RuntimeUnavailable, match="runs 0.3 s after its kill"):
        asyncio.run(handle_on(engine).kill())
    assert len(engine.passes) > 1


def test_a_kill_is_done_once_the_guest_has_ended():
    engine = Engine(starting=10**6, guest_running=False)
    asyncio.run(handle_on(engine).kill())
    assert len(engine.passes) == 1


@pytest.mark.parametrize("stalled", ["capture", "request"])
def test_a_kill_raises_at_its_deadline_though_the_engine_does_not_answer(
    monkeypatch, stalled
):
    monkeypatch.setattr(docker, "KILL_SECONDS", 0.3)
    engine = Engine(starting=10**6)

    async def never(*_a, **_k):
        await asyncio.sleep(30)

    setattr(engine, stalled, never)

    async def killed():
        async with asyncio.timeout(3):  # the test's own guard, far past the kill's
            await handle_on(engine).kill()

    with pytest.raises(base.RuntimeUnavailable, match="runs 0.3 s after its kill"):
        asyncio.run(killed())


def test_an_exec_keeps_its_engine_id_from_its_start_to_its_exit_code(tmp_path):
    kept = []

    async def request(method, path, body=None, attach=False, **_):
        if path.endswith("/exec"):
            return 201, {"Id": "e"}
        if attach:
            kept.append({p.name: p.read_text() for p in tmp_path.iterdir()})
            reader = asyncio.StreamReader()
            reader.feed_eof()
            return reader, Mock()
        if path.startswith("/containers/json"):
            return 200, [{"Id": "g", "Labels": {}}]
        return 200, {"ExitCode": 0, "Running": False, "State": {"Running": True}}

    async def ran():
        runtime = DockerRuntime("ours", Mock(request=request), execs=tmp_path)
        env = {base.EXEC_TOKEN: "ex_1"}
        spec = base.ExecSpec(["true"], "/", env, None, "agent", 5)
        return await (await runtime.exec("i-a", spec)).wait()

    assert asyncio.run(ran()).exit_code == 0
    assert kept == [{"ex_1": "e"}]
    assert list(tmp_path.iterdir()) == []


def test_an_orphan_ends_only_on_the_engines_word(monkeypatch, tmp_path):
    """No process carries the token, so only the engine says the command ended: the
    kill names its pid, as the exec's user, until the engine gives its exit code."""
    (tmp_path / "4242").mkdir()
    (tmp_path / "4242" / "status").write_text("NSpid:\t4242\t17\n")
    monkeypatch.setattr(docker, "PROC", tmp_path)
    (tmp_path / "execs").mkdir()
    (tmp_path / "execs" / "ex_1").write_text("e")

    def orphan(engine):
        runtime = DockerRuntime("ours", Mock(request=engine.request))
        runtime.execs, runtime.capture = tmp_path / "execs", engine.capture
        return runtime.end_orphan("i-a", "ex_1")

    monkeypatch.setattr(docker, "KILL_SECONDS", 0.3)
    with pytest.raises(base.RuntimeUnavailable, match="still runs"):
        asyncio.run(orphan(Engine(starting=10**6, pid=4242)))
    assert (tmp_path / "execs" / "ex_1").exists()

    engine = Engine(starting=2, pid=4242)
    assert asyncio.run(orphan(engine)) == 137
    assert engine.passes == [("g", base.kill_by_token("ex_1", "17"), "201000")] * 3
    assert not (tmp_path / "execs" / "ex_1").exists()
    assert asyncio.run(orphan(Engine(starting=0))) is None

    class Unstarted(Engine):  # created, and its hostboxd died before the start
        async def request(self, method, path, body=None, **_):
            if path == "/exec/e/json":
                return 200, {"Running": False, "Pid": 0, "ExitCode": None}
            return await super().request(method, path, body)

    (tmp_path / "execs" / "ex_1").write_text("e")
    engine = Unstarted(starting=10**6)
    assert asyncio.run(orphan(engine)) == 137 and engine.passes == []
    assert not (tmp_path / "execs" / "ex_1").exists()

    monkeypatch.setattr(docker, "PROC", tmp_path / "none")  # hostboxd off the host
    engine = Engine(starting=0, pid=4242)
    asyncio.run(handle_on(engine).kill())
    assert engine.passes == [("g", base.kill_by_token("t"), "agent")]
