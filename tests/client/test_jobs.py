from asyncio import Event
from datetime import UTC, datetime, timedelta
from time import sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client import jobs
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.engine import reaper
from hostbox.runtime.base import kill_by_token
from hostbox.runtime.fake import COUNTER, FakeRuntime
from hostbox.store.store import Store

URL = "http://127.0.0.1:8817"
BASE = Template(
    id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256
)
PAST_IDLE = timedelta(seconds=90)
DOCKER = pytest.param("docker", marks=pytest.mark.docker)
ON_DOCKER = pytest.mark.parametrize("runtime", [DOCKER], indirect=True)


class LosesAnAnswer(httpx.BaseTransport):
    def __init__(self, inner):
        self.inner, self.lost = inner, False

    def handle_request(self, request):
        response = self.inner.handle_request(request)
        if request.url.path.endswith("/exec") and not self.lost:
            self.lost = True
            raise httpx.ReadError("the connection dropped after the job started")
        return response


@pytest.fixture
def ahead():
    return [timedelta()]


@pytest.fixture
def eager(monkeypatch):
    monkeypatch.setattr(reaper, "TICK_SECONDS", 0)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture(params=["fake", DOCKER])
def runtime(request, store):
    if request.param == "docker":
        docker = request.getfixturevalue("docker_runtimes")
        docker.install_ids["ours"] = store.meta.install_id
        return docker()
    caps = Capabilities(True, False, False, False, 0)
    return FakeRuntime(caps, store.meta.install_id, templates=(BASE,))


@pytest.fixture
def served(store, runtime, ahead):
    host = Host(budget=Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4))
    app = create_app(
        store, runtime, host, "hbo_t", now=lambda: datetime.now(UTC) + ahead[0]
    )
    # Its own loop would read the shifted clock between a test's steps.
    app.state.reaper.run = Event().wait
    with TestClient(app, base_url=URL) as test_client:
        yield test_client._transport


@pytest.fixture
def client(served):
    connected = Client(URL, "hbo_t", transport=served)
    connected.settle(connected.create({"name": "t", "idleAfterSeconds": 60}))
    return connected


def test_job_outlives_the_connection(client, served):
    job = jobs.start(client, "t", {"cmd": COUNTER})
    assert job["status"] == "running"
    client._http.close()

    later = Client(URL, "hbo_t", transport=served)
    assert jobs.status(later, "t", job["id"]) == job
    assert jobs.listed(later, "t") == {"jobs": [job]}
    first = later.exec("t", {"cmd": "cat /data/count"})["stdout"]
    sleep(0.5)
    assert len(later.exec("t", {"cmd": "cat /data/count"})["stdout"]) > len(first)
    assert jobs.status(later, "t", job["id"]) == job


def test_status_is_lost_after_stop(client):
    cut = jobs.start(client, "t", {"cmd": COUNTER})["id"]
    ended = jobs.start(client, "t", {"argv": ["cat", "/data/none"]})["id"]
    client.settle(client.act("t", "stop"))
    client.settle(client.act("t", "start"))
    assert jobs.status(client, "t", cut)["status"] == "lost"
    assert jobs.status(client, "t", ended)["status"] == "exited(1)"


@pytest.mark.parametrize("runtime", ["fake"], indirect=True)
def test_only_the_test_reaps_on_its_shifted_clock(eager, client, ahead):
    ahead[0] += PAST_IDLE
    sleep(0.2)
    assert [a["type"] for a in client.reap()["reaper"]["actions"]] == ["stop"]


def test_wait_holds_a_lease(client, ahead, monkeypatch):
    job = jobs.start(client, "t", {"cmd": COUNTER})["id"]

    def nap(_):
        ahead[0] += PAST_IDLE
        assert client.reap()["reaper"]["actions"] == []
        jobs.kill(client, "t", job)

    monkeypatch.setattr(jobs, "sleep", nap)
    assert jobs.wait(client, "t", job)["status"] == "exited(143)"
    ahead[0] += PAST_IDLE
    assert [a["type"] for a in client.reap()["reaper"]["actions"]] == ["stop"]


@pytest.mark.parametrize("runtime", ["fake"], indirect=True)
def test_a_renewed_lease_holds_however_long_the_job_takes_to_end(
    client, ahead, monkeypatch
):
    job = jobs.start(client, "t", {"cmd": COUNTER})["id"]
    naps = []

    def nap(_):
        naps.append(ahead)
        ahead[0] += PAST_IDLE
        assert client.reap()["reaper"]["actions"] == []
        if len(naps) == 5:
            jobs.kill(client, "t", job)

    monkeypatch.setattr(jobs, "sleep", nap)
    assert jobs.wait(client, "t", job)["status"] == "exited(143)"


def test_follow_holds_a_lease_and_ends_with_the_job(client, ahead, monkeypatch):
    job = jobs.start(client, "t", {"cmd": COUNTER})["id"]

    def nap(_):
        ahead[0] += PAST_IDLE
        assert client.reap()["reaper"]["actions"] == []
        jobs.kill(client, "t", job)

    monkeypatch.setattr(jobs, "sleep", nap)
    assert jobs.follow(client, "t", job, print)["status"] == "exited(143)"
    ahead[0] += PAST_IDLE
    assert [a["type"] for a in client.reap()["reaper"]["actions"]] == ["stop"]


def test_a_start_needs_exactly_one_of_cmd_and_argv(client):
    for command in ({}, {"cmd": "x", "argv": ["x"]}, {"argv": []}):
        with pytest.raises(HostboxError) as caught:
            jobs.start(client, "t", command)
        assert (caught.value.code, caught.value.status) == ("bad_request", 400)


def test_a_wait_that_runs_out_answers_the_job_running(client, monkeypatch):
    job = jobs.start(client, "t", {"cmd": COUNTER})
    monkeypatch.setattr(jobs, "sleep", lambda _: pytest.fail("the wait was over"))
    assert jobs.wait(client, "t", job["id"], seconds=0) == job


def test_a_start_whose_answer_is_lost_starts_one_job(served):
    lossy = Client(URL, "hbo_t", transport=LosesAnAnswer(served))
    lossy.settle(lossy.create({"name": "t"}))
    job = jobs.start(lossy, "t", {"cmd": COUNTER})
    assert jobs.listed(lossy, "t") == {"jobs": [job]}


def test_the_log_outlasts_the_job_and_an_ended_job_takes_no_kill(client):
    job = jobs.start(client, "t", {"cmd": "echo hi"})
    assert job["status"] == "exited(0)"
    assert jobs.logs(client, "t", job["id"]) == {"id": job["id"], "log": "hi\n"}
    assert jobs.logs(client, "t", job["id"], tail=0)["log"] == ""
    assert jobs.kill(client, "t", job["id"], "KILL") == job


def test_a_refusal_is_a_client_error(client):
    with pytest.raises(HostboxError, match="no job"):
        jobs.wait(client, "t", "none")
    with pytest.raises(HostboxError, match="signal"):
        jobs.kill(client, "t", "none", "NOPE")


@ON_DOCKER
def test_a_kill_reaches_what_the_job_started_and_records_the_code(client):
    line = "sleep 300 & echo $! > /data/child; wait"
    job = jobs.start(client, "t", {"cmd": line})["id"]
    jobs.kill(client, "t", job, "KILL")
    assert jobs.wait(client, "t", job)["status"] == "exited(137)"
    assert client.exec("t", {"cmd": "kill -0 $(cat /data/child)"})["exitCode"] != 0


@ON_DOCKER
def test_the_exec_that_started_a_job_cannot_kill_it(client):
    argv = ["hostbox-job", "start", "j", "--", "sleep", "300"]
    started = client.exec("t", {"argv": argv})
    assert client.exec("t", {"argv": kill_by_token(started["id"])})["exitCode"] == 0
    assert jobs.status(client, "t", "j")["status"] == "running"


@ON_DOCKER
def test_one_id_runs_once_and_a_start_that_died_early_runs_it(client):
    client.exec("t", {"cmd": "cd /data; mkdir -p .hostbox/jobs/j; touch $_/lock"})
    assert jobs.status(client, "t", "j")["status"] == "lost"
    argv = ["hostbox-job", "start", "j", "--", "bash", "-c", "echo ran >> /data/ran"]
    for _ in range(2):
        assert client.exec("t", {"argv": argv})["exitCode"] == 0
    assert jobs.wait(client, "t", "j")["status"] == "exited(0)"
    assert client.exec("t", {"argv": argv})["stdout"] == "j exited(0)\n"
    assert client.exec("t", {"cmd": "cat /data/ran"})["stdout"] == "ran\n"


def test_follow_shows_all_of_a_line_longer_than_an_answer(client, monkeypatch):
    monkeypatch.setattr(jobs, "POLL_SECONDS", 0.05)
    job = jobs.start(client, "t", {"cmd": "true"})["id"]
    assert jobs.wait(client, "t", job)["status"] == "exited(0)"
    log = b"\xff" + "é".encode() * 2**20 + b"\nEND\n"
    client.write_file("t", f"/data/.hostbox/jobs/{job}/log", log)
    shown = []
    assert jobs.follow(client, "t", job, shown.append)["status"] == "exited(0)"
    assert "".join(shown) == log.decode(errors="replace")
    assert len([x for x in shown if x]) > 1


@ON_DOCKER
def test_follow_keeps_a_line_whole_and_shows_each_once(client, monkeypatch):
    monkeypatch.setattr(jobs, "POLL_SECONDS", 0.05)
    line = "printf 'a\\nb'; sleep 0.5; printf 'c\\nd'"
    job = jobs.start(client, "t", {"cmd": line})["id"]
    shown = []
    assert jobs.follow(client, "t", job, shown.append)["status"] == "exited(0)"
    assert [x for x in shown if x] == ["a\n", "bc\n", "d"]


@ON_DOCKER
def test_follow_reads_a_log_longer_than_one_answer(client):
    job = jobs.start(client, "t", {"cmd": "seq 400000"})["id"]
    shown = []
    jobs.follow(client, "t", job, shown.append)
    assert "".join(shown).split() == [str(n) for n in range(1, 400001)]


@ON_DOCKER
def test_a_job_that_a_signal_pauses_is_still_running(client):
    job = jobs.start(client, "t", {"cmd": "sleep 300"})["id"]
    assert jobs.kill(client, "t", job, "STOP")["status"] == "running"
    sleep(0.2)
    assert jobs.status(client, "t", job)["status"] == "running"
    jobs.kill(client, "t", job, "KILL")
    assert jobs.wait(client, "t", job)["status"] == "exited(137)"


@pytest.mark.parametrize("runtime", ["fake"], indirect=True)
def test_tail_longer_than_the_log_returns_every_line(client):
    job = jobs.start(client, "t", {"argv": ["echo", "first\nsecond"]})
    assert jobs.logs(client, "t", job["id"], tail=3)["log"] == "first\nsecond\n"


@pytest.mark.parametrize("runtime", ["fake"], indirect=True)
def test_an_unrelated_log_file_is_not_a_job(client):
    client.exec("t", {"cmd": "touch /data/log"})
    assert jobs.listed(client, "t") == {"jobs": []}


@pytest.mark.parametrize("runtime", ["fake"], indirect=True)
def test_a_log_without_a_job_lock_is_ignored(client):
    made = jobs.start(client, "t", {"argv": ["echo", "real job"]})
    client.exec("t", {"cmd": "touch /data/.hostbox/jobs/foo/log"})
    assert jobs.listed(client, "t") == {"jobs": [made]}
    for read in (jobs.status, jobs.logs):
        with pytest.raises(HostboxError) as missing:
            read(client, "t", "foo")
        assert missing.value.code == "not_found"


@pytest.mark.parametrize("runtime", ["fake"], indirect=True)
def test_a_lock_without_a_pid_allows_one_start(client):
    client.exec("t", {"cmd": "touch /data/.hostbox/jobs/foo/lock"})
    assert jobs.listed(client, "t") == {"jobs": [{"id": "foo", "status": "lost"}]}
    assert jobs.logs(client, "t", "foo")["log"] == ""
    for word in ("first", "retry"):
        jobs.helper(client, "t", "start", "foo", "--", "echo", word)
    assert jobs.logs(client, "t", "foo")["log"] == "first\n"
