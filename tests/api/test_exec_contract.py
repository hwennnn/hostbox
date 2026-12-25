import asyncio
import json
import socket
from contextlib import ExitStack, contextmanager, suppress
from threading import Thread
from time import monotonic, sleep

import httpx
import pytest
import uvicorn

from hostbox.api.app import create_app
from hostbox.api.exec import stop
from hostbox.api.host import Host
from hostbox.api.linger import Lingering
from hostbox.client.client import Client, HostboxError
from hostbox.domain.types import Budget, Template
from hostbox.runtime.base import ExecSpec, RuntimeUnavailable
from hostbox.runtime.fake import COUNTER, INTERLEAVED, SPLIT_CHARACTER

RESULT = {
    "id", "stdout", "stderr", "exitCode", "signal", "timedOut", "truncated",
    "oomKilled", "durationMs",
}  # fmt: skip


SSE = {"Accept": "text/event-stream"}


def parsed(text):
    events = []
    for block in filter(None, text.split("\n\n")):
        if block.startswith(":"):
            events.append((block, None))
            continue
        name, data = block.split("\n")
        events.append((name.removeprefix("event: "), json.loads(data[6:])))
    return events


class Rig:
    def __init__(self, server, runtime, store):
        self.server, self.runtime, self.store = server, runtime, store
        self.client = Client(server.url, "hbo_t")
        self.http = self.client._http
        made = self.client.create({"name": "t"})
        self.machine = self.client.settle(made, 60)

    def post(self, timeout=30, headers=None, **body):
        path = f"/v1/machines/{self.machine['id']}/exec"
        return self.http.post(path, json=body, timeout=timeout, headers=headers)

    def run(self, **body):
        response = self.post(**body)
        assert response.status_code == 200, response.text
        return response.json()

    def stream(self, **body):
        response = self.post(headers=SSE, **body)
        assert response.status_code == 200, response.text
        assert response.headers["content-type"].startswith("text/event-stream")
        return parsed(response.text)

    def refused(self, status, code, **body):
        response = self.post(**body)
        assert response.status_code == status, response.text
        assert response.json()["error"]["code"] == code
        return response.json()["error"]

    def counted(self):
        return self.run(cmd="cat /data/count")["stdout"]

    def counted_past_the_api(self):
        with self.store.transaction() as tx:
            instance_id = tx.machine(self.machine["id"]).instance_id
        spec = ExecSpec(["cat", "/data/count"], "/", {}, None, "agent", 10)

        async def read():
            handle = await self.runtime.exec(instance_id, spec)
            parts = [data async for stream, data in handle.output()]
            await handle.wait()
            return b"".join(parts)

        return asyncio.run(read())

    def assert_counter_stopped(self, counted=None):
        counted = counted or self.counted
        deadline = monotonic() + 10
        while monotonic() < deadline:
            before = counted()
            sleep(0.3)
            if counted() == before:
                return
        pytest.fail("the command went on after it should have been killed")

    def hold_a_command(self, headers):
        def hold():
            with suppress(httpx.TransportError):
                self.post(cmd=COUNTER, headers=headers, timeout=20)

        Thread(target=hold, daemon=True).start()
        deadline = monotonic() + 10
        while not self.counted():
            assert monotonic() < deadline

    def assert_command_recorded_as_ended(self):
        with self.store.transaction() as tx:
            rows = tx.execs(self.machine["id"])
        (row,) = [row for row in rows if row.command == COUNTER]
        assert row.exit_code is not None


class Listening:
    def __init__(self, make, **more):
        held = socket.create_server(("127.0.0.1", 0))
        port = held.getsockname()[1]
        self.app = app = make(port=port)
        more = {"log_level": "critical", "http": Lingering, **more}
        config = uvicorn.Config(app, timeout_graceful_shutdown=0, **more)
        self.server = uvicorn.Server(config)
        self.thread = Thread(target=self.server.run, args=([held],), daemon=True)
        self.thread.start()
        while not self.server.started:
            sleep(0.01)
        self.url = f"http://127.0.0.1:{port}"

    def cancel_requests(self):
        tasks = tuple(self.server.server_state.tasks)
        for task in tasks:
            task.get_loop().call_soon_threadsafe(task.cancel)
        deadline = monotonic() + 5
        while not all(task.done() for task in tasks):
            assert monotonic() < deadline
            sleep(0.01)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(10)
        assert not self.thread.is_alive()


@contextmanager
def listening(make, **more):
    server = Listening(make, **more)
    try:
        yield server
    finally:
        server.stop()


def served(store, runtime, digest, port=8817):
    budget = Budget(max_instances=5, mem_budget_mib=4096, vcpu_budget=5)
    template = Template(
        id="base", version="1", digest=digest, desktop=False, min_mem_mib=256
    )

    async def templates():
        # The real listing also selects the image for Docker volume holders.
        if hasattr(runtime, "newest"):
            runtime.newest = template.digest
        return [template]

    runtime.list_templates = templates
    return create_app(store, runtime, Host(budget=budget), "hbo_t", port=port)


def test_nonzero_exit_is_200(rig):
    result = rig.run(cmd="cat /data/nope")
    assert set(result) == RESULT
    assert result["id"].startswith("ex_")
    assert result["exitCode"] == 1
    assert "No such file" in result["stderr"]
    assert (result["timedOut"], result["truncated"]) == (False, False)


def test_timeout_is_124(rig):
    result = rig.run(cmd=COUNTER, timeoutSeconds=1)
    assert (result["exitCode"], result["timedOut"]) == (124, True)
    rig.assert_counter_stopped()


def test_output_cut_at_1_mib(rig):
    result = rig.run(cmd="head -c 2M /dev/zero")
    assert (result["exitCode"], result["truncated"]) == (0, True)
    assert len(result["stdout"]) == 2**20
    assert rig.run(cmd="head -c 1M /dev/zero")["truncated"] is False


def test_stream_events_in_order(rig):
    events = rig.stream(cmd=INTERLEAVED)
    said = [(name, data["data"]) for name, data in events[:-1]]
    assert said == [("stdout", "one\n"), ("stderr", "two\n"), ("stdout", "three\n")]
    name, ending = events[-1]
    assert name == "exit"
    assert set(ending) == RESULT - {"stdout", "stderr", "truncated"}
    assert ending["id"].startswith("ex_")
    assert (ending["exitCode"], ending["timedOut"]) == (0, False)


def test_streamed_output_has_no_cap(rig):
    events = rig.stream(cmd="head -c 3M /dev/zero")
    assert sum(len(data["data"]) for _, data in events[:-1]) == 3 * 2**20
    assert events[-1][1]["exitCode"] == 0


def test_a_character_split_between_chunks_stays_whole(rig):
    events = rig.stream(cmd=SPLIT_CHARACTER)
    assert "".join(data["data"] for _, data in events[:-1]) == "é"


def test_a_stream_times_out_with_124(rig):
    name, ending = rig.stream(cmd=COUNTER, timeoutSeconds=1)[-1]
    assert (name, ending["exitCode"], ending["timedOut"]) == ("exit", 124, True)
    rig.assert_counter_stopped()


def test_stopped_machine_is_409(rig):
    rig.client.settle(rig.client.act(rig.machine["id"], "stop"), 60)
    rig.refused(409, "machine_not_running", cmd="true")
    rig.refused(409, "machine_not_running", cmd="true", headers=SSE)


def test_disconnect_kills_the_command(rig):
    with pytest.raises(httpx.ReadTimeout):
        rig.post(cmd=COUNTER, timeout=1)
    rig.assert_counter_stopped()


def test_disconnect_kills_a_streamed_command(rig):
    path = f"/v1/machines/{rig.machine['id']}/exec"
    body = {"cmd": COUNTER}
    with rig.http.stream("POST", path, json=body, headers=SSE) as response:
        assert response.status_code == 200
    rig.assert_counter_stopped()


@pytest.mark.docker
def test_a_client_that_stops_reading_blocks_the_guest(docker):
    path = f"/v1/machines/{docker.machine['id']}/exec"
    body = {"cmd": "head -c 256M /dev/zero; touch /data/done"}
    with docker.http.stream("POST", path, json=body, headers=SSE):
        sleep(3)
        assert docker.run(cmd="cat /data/done")["exitCode"] == 1
    sleep(1)
    assert docker.run(cmd="cat /data/done")["exitCode"] == 1


def test_a_kill_that_waits_for_the_output_to_be_read_still_ends():
    class Engine:
        drained = asyncio.Event()

        async def kill(self):
            await self.drained.wait()

        async def output(self):
            yield "stdout", b"x"
            self.drained.set()

    asyncio.run(asyncio.wait_for(stop(Engine()), 2))


def test_the_client_reads_the_events(rig):
    events = list(rig.client.exec_events(rig.machine["id"], {"cmd": INTERLEAVED}))
    assert [name for name, _ in events] == ["stdout", "stderr", "stdout", "exit"]
    with pytest.raises(HostboxError) as refused:
        list(rig.client.exec_events("nope", {"cmd": "true"}))
    assert refused.value.status == 404


def test_a_quiet_stream_pings(fake, monkeypatch):
    monkeypatch.setattr("hostbox.api.exec.PING_SECONDS", 0.05)
    events = fake.stream(cmd=COUNTER, timeoutSeconds=1)
    assert (": ping", None) in events
    assert events[-1][0] == "exit"


def test_a_host_lost_mid_stream_ends_in_an_error_event(fake, monkeypatch):
    async def lost(_):
        raise RuntimeUnavailable("gone")

    monkeypatch.setattr("hostbox.runtime.fake._Process.wait", lost)
    name, body = fake.stream(cmd="true")[-1]
    assert name == "error"
    assert body["error"]["code"] == "host_unavailable"
    assert body["error"]["retryable"] is False
    assert "gone" not in body["error"]["message"]
    fake.refused(503, "host_unavailable", cmd="true")
    with pytest.raises(HostboxError) as lost_stream:
        list(fake.client.exec_events("t", {"cmd": "true"}))
    assert lost_stream.value.code == "host_unavailable"


def test_a_cmd_that_starts_with_a_dash_is_a_command(rig):
    result = rig.run(cmd="-x")
    assert result["exitCode"] == 127
    assert "command not found" in result["stderr"]


def test_a_cwd_that_is_no_directory_is_refused_before_the_command(rig):
    error = rig.refused(400, "bad_request", cmd="touch /data/ran", cwd="/nope")
    assert "/nope" in error["message"]
    assert "OCI" not in error["message"]
    assert rig.run(cmd="cat /data/ran")["exitCode"] == 1
    rig.refused(400, "bad_request", cmd="true", cwd="relative")


def test_cwd_envs_stdin_and_argv_reach_the_command(rig):
    assert rig.run(cmd="pwd")["stdout"] == "/data/home\n"
    assert rig.run(cmd="pwd", cwd="/tmp")["stdout"] == "/tmp\n"
    said = rig.run(cmd="printenv WHO", envs={"WHO": "me"})
    assert said["stdout"] == "me\n"
    assert rig.run(argv=["echo", "a  b"])["stdout"] == "a  b\n"
    assert rig.run(cmd="cat", stdin="héllo")["stdout"] == "héllo"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"cmd": "true", "argv": ["true"]},
        {"argv": []},
        {"cmd": "a\0b"},
        {"argv": ["a\0b"]},
        {"cmd": "true", "envs": {"A": "b\0"}},
        {"cmd": "true", "cwd": "/a\0"},
        {"cmd": "x" * (2**16 + 1)},
        {"cmd": "é" * 2**15 + "é"},
        {"cmd": "true", "timeoutSeconds": 601},
        {"cmd": "true", "timeoutSeconds": 0},
        {"cmd": "true", "envs": {"HOSTBOX_EXEC": "forged"}},
    ],
)
def test_a_bad_body_is_400(fake, body):
    fake.refused(400, "bad_request", **body)


def test_stdin_over_1_mib_is_too_large(fake):
    fake.refused(413, "too_large", cmd="cat", stdin="é" * (2**19 + 1))
    assert fake.run(cmd="cat", stdin="x" * 2**20)["stdout"] == "x" * 2**20


def test_nine_at_once_on_one_machine_is_429(fake):
    def hold():
        with pytest.raises(httpx.ReadTimeout):
            fake.post(cmd=COUNTER, timeout=1)

    threads = [Thread(target=hold) for _ in range(8)]
    for thread in threads:
        thread.start()
    sleep(0.5)
    error = fake.refused(429, "concurrency_limit", cmd="true")
    assert error["retryable"] is True
    for thread in threads:
        thread.join()
    deadline = monotonic() + 5
    while fake.post(cmd="true").status_code == 429:
        assert monotonic() < deadline


def test_thirty_three_at_once_on_a_host_is_429(fake):
    made = [fake.client.create({"name": f"m{n}"}) for n in range(4)]
    idle = [fake.client.settle(machine, 60)["id"] for machine in made]
    full = [fake.machine["id"], *idle[:3]]
    body = {"cmd": COUNTER}
    with ExitStack() as held:
        for id in full * 8:
            path = f"/v1/machines/{id}/exec"
            opened = fake.http.stream("POST", path, json=body, headers=SSE)
            assert held.enter_context(opened).status_code == 200
        response = fake.http.post(f"/v1/machines/{idle[3]}/exec", json={"cmd": "true"})
        assert response.status_code == 429, response.text
        assert response.json()["error"]["code"] == "concurrency_limit"
        assert response.json()["error"]["retryable"] is True
    deadline = monotonic() + 5
    while fake.post(cmd="true").status_code == 429:
        assert monotonic() < deadline


modes = pytest.mark.parametrize("headers", [None, SSE], ids=["buffered", "streamed"])


@modes
def test_a_cancelled_request_kills_its_command(rig, headers):
    rig.hold_a_command(headers)
    rig.server.cancel_requests()
    rig.assert_counter_stopped()
    rig.assert_command_recorded_as_ended()


def test_a_cancelled_request_kills_its_command_with_the_client_still_there(fake):
    app = fake.server.app
    path = f"/v1/machines/{fake.machine['id']}/exec"
    token = {"Authorization": "Bearer hbo_t"}

    async def cancelled():
        transport = httpx.ASGITransport(app)
        base = fake.server.url
        async with httpx.AsyncClient(transport=transport, base_url=base) as client:
            body = {"cmd": COUNTER}
            request = asyncio.create_task(client.post(path, json=body, headers=token))
            while not app.state.running:
                assert not request.done(), request.result().text
                await asyncio.sleep(0.01)
            (run,) = app.state.running.values()
            request.cancel()
            await asyncio.wait({run.ended}, timeout=5)
            assert run.ended.done()
            return run.ended.result()

    assert asyncio.run(cancelled()).exit_code == 137


@modes
def test_no_command_outlives_a_cancelled_request_and_a_shutdown(rig, headers):
    rig.hold_a_command(headers)
    rig.server.cancel_requests()
    rig.server.stop()
    rig.assert_counter_stopped(rig.counted_past_the_api)
    rig.assert_command_recorded_as_ended()


@modes
def test_a_shutdown_kills_a_command_still_running(rig, headers):
    rig.hold_a_command(headers)
    rig.server.stop()
    rig.assert_counter_stopped(rig.counted_past_the_api)
    rig.assert_command_recorded_as_ended()


def test_an_exec_leaves_a_record_and_counts_as_activity(fake):
    before = fake.client.machine("t")["revision"]
    result = fake.run(cmd="x" * 5000 + " é")
    with fake.store.transaction() as tx:
        (row,) = tx.execs(fake.machine["id"])
    assert (row.id, row.exit_code, row.timed_out) == (result["id"], 127, False)
    assert len(row.command) == 4096
    assert row.duration_ms == result["durationMs"]
    assert fake.client.machine("t")["revision"] > before


def test_a_record_of_a_timeout_says_so(fake):
    fake.run(cmd=COUNTER, timeoutSeconds=1)
    with fake.store.transaction() as tx:
        (row,) = tx.execs(fake.machine["id"])
    assert (row.exit_code, row.timed_out) == (124, True)


def test_a_host_that_goes_away_says_the_command_may_have_run(fake):
    fake.runtime.faults.unavailable = "gone"
    error = fake.refused(503, "host_unavailable", cmd="true")
    assert error["retryable"] is False
    assert "gone" not in error["message"]
    error = fake.refused(503, "host_unavailable", cmd="true", cwd="/tmp")
    assert error["retryable"] is True
    fake.runtime.faults.unavailable = None
    assert fake.run(cmd="true")["exitCode"] == 0


def test_capped_fake_exec_releases_its_seat_after_a_bounded_prefix(fake, monkeypatch):
    from hostbox.runtime import fake as runtime

    visited = []

    def bounded_range(*args):
        for start in range(*args):
            visited.append(start)
            assert len(visited) <= 2, "capture kept walking discarded zero blocks"
            yield start

    monkeypatch.setattr(runtime, "range", bounded_range, raising=False)
    result = fake.run(cmd="head -c 32M /dev/zero", timeoutSeconds=1)
    assert result["stdout"] == "\0" * 2**20 and result["stderr"] == ""
    assert result["exitCode"] == 0 and not result["timedOut"] and result["truncated"]
    assert not fake.seats.taken
    assert fake.run(cmd="true")["exitCode"] == 0


def test_capture_reports_an_earlier_runtime_cut(fake, monkeypatch):
    from hostbox.runtime.base import ExitStatus
    from hostbox.runtime.held_output import HeldOutput

    async def interrupted(instance_id, spec):
        handle = HeldOutput()
        await handle.hold("stdout", b"partial")
        handle.cut.add("stdout")  # The connection ended inside the next frame.
        handle.chunks.put_nowait(None)
        status = ExitStatus(17, None, False, False)
        handle.ended = asyncio.create_task(asyncio.sleep(0, result=status))
        return handle

    monkeypatch.setattr(fake.runtime, "exec", interrupted)
    result = fake.run(cmd="true")
    assert result["exitCode"] == 17 and result["stdout"] == "partial"
    assert result["truncated"] is True
