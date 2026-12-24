import json
import socket
from errno import ECONNREFUSED

import httpx
import pytest
from fastapi.testclient import TestClient

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client import client as module
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

URL = "http://127.0.0.1:8817"
BASE = Template(
    id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256
)
OPERATION = {"id": "op_1", "machineId": "m_1", "state": "running"}


def refusal(status, code, retryable=False, after=None, **extra):
    return httpx.Response(status, json={"error": extra | {
        "code": code, "message": "said", "requestId": "req_1", "retryable": retryable,
        "retryAfterSeconds": after, "operationId": None,
    }})  # fmt: skip


class Script(httpx.BaseTransport):
    def __init__(self, *answers):
        self.answers, self.requests = list(answers), []

    def handle_request(self, request):
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


class LosesTheAnswer(httpx.BaseTransport):
    def __init__(self, inner):
        self.inner, self.keys, self.lost = inner, [], False

    def handle_request(self, request):
        response = self.inner.handle_request(request)
        if request.method == "POST":
            self.keys.append(request.headers["idempotency-key"])
            if not self.lost:
                self.lost = True
                raise httpx.ReadError("the connection dropped after the commit")
        return response


@pytest.fixture(autouse=True)
def slept(monkeypatch):
    naps, now = [], [0.0]

    def nap(seconds):
        naps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(module, "sleep", nap)
    monkeypatch.setattr(module, "monotonic", lambda: now[0])
    return naps


def scripted(*answers):
    script = Script(*answers)
    return Client(URL, "hbo_t", transport=script), script


@pytest.fixture
def served(tmp_path):
    store = Store(tmp_path / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, "i", templates=(BASE,))
    budget = Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4)
    app = create_app(store, runtime, Host(budget=budget), "hbo_t")
    with TestClient(app, base_url=URL) as test_client:
        yield test_client._transport
    store.close()


def test_a_lost_answer_is_retried_with_one_key_and_makes_one_machine(served):
    lossy = LosesTheAnswer(served)
    client = Client(URL, "hbo_t", transport=lossy)
    machine = client.settle(client.create({"name": "t"}))
    assert machine["state"] == "running"
    assert len(lossy.keys) == 2 and len(set(lossy.keys)) == 1
    assert [m["name"] for m in client.machines()] == ["t"]


def test_each_call_gets_its_own_key_and_a_callers_key_is_kept():
    client, script = scripted(httpx.Response(202, json=OPERATION))
    client.act("t", "stop")
    client.act("t", "stop")
    client.act("t", "stop", key="mine")
    keys = [r.headers["idempotency-key"] for r in script.requests]
    assert keys[0] != keys[1] and keys[2] == "mine"


def test_a_post_without_a_key_is_never_sent_twice(slept):
    client, script = scripted(httpx.ReadError("dropped"))
    with pytest.raises(HostboxError) as caught:
        client.request("POST", "/v1/machines/t/exec", body={"cmd": "rm -rf x"})
    assert len(script.requests) == 1 and slept == []
    assert caught.value.code == "host_unavailable"
    assert caught.value.retryable is False


def test_a_refusal_on_a_post_without_a_key_is_not_retried():
    client, script = scripted(refusal(429, "concurrency_limit", True))
    with pytest.raises(HostboxError):
        client.request("POST", "/v1/machines/t/exec", body={"cmd": "true"})
    assert len(script.requests) == 1


def test_a_read_survives_a_dropped_connection():
    dropped = httpx.ConnectError("refused")
    client, script = scripted(dropped, httpx.Response(200, json={}))
    assert client.machine("t") == {}
    assert len(script.requests) == 2


def test_healthz_answers_now_and_does_not_retry(slept):
    client, script = scripted(httpx.ConnectError("refused"))
    with pytest.raises(HostboxError):
        client.healthz()
    assert len(script.requests) == 1 and slept == []


def test_a_retryable_refusal_waits_what_the_server_asked(slept):
    busy = refusal(409, "control_held", True, 5)
    client, script = scripted(busy, httpx.Response(202, json=OPERATION))
    assert client.act("t", "start") == OPERATION
    assert slept == [5]
    keys = {r.headers["idempotency-key"] for r in script.requests}
    assert len(keys) == 1


def test_a_wait_past_the_budget_goes_back_to_the_caller(slept):
    client, script = scripted(refusal(503, "no_capacity", True, 30))
    with pytest.raises(HostboxError) as caught:
        client.create({"failFast": True})
    assert len(script.requests) == 1 and slept == []
    assert caught.value.error["retryAfterSeconds"] == 30


def test_retries_stop_at_the_budget(slept):
    client, script = scripted(httpx.ConnectError("refused"))
    with pytest.raises(HostboxError) as caught:
        client.host()
    assert 0 < sum(slept) <= module.RETRY_BUDGET_SECONDS
    assert len(script.requests) == len(slept) + 1
    assert "cannot reach hostboxd" in caught.value.message
    assert caught.value.retryable is True


@pytest.mark.parametrize(
    "answer",
    [refusal(500, "internal"), refusal(404, "not_found"), refusal(409, "name_taken")],
)
def test_a_refusal_not_marked_retryable_is_sent_once(answer):
    client, script = scripted(answer)
    with pytest.raises(HostboxError):
        client.create({})
    assert len(script.requests) == 1


def test_every_error_field_survives():
    answer = refusal(409, "unsupported_on_runtime", capability="suspend")
    client, _ = scripted(answer)
    with pytest.raises(HostboxError) as caught:
        client.act("t", "suspend")
    error = caught.value
    assert error.status == 409
    assert error.error == answer.json()["error"]
    assert (error.code, error.message) == ("unsupported_on_runtime", "said")


def test_a_body_that_is_not_ours_is_still_an_error():
    client, _ = scripted(httpx.Response(502, text="<html>bad gateway</html>"))
    with pytest.raises(HostboxError) as caught:
        client.host()
    assert caught.value.status == 502
    assert caught.value.code == "internal"
    assert "502" in caught.value.message


def test_wait_follows_the_operation_to_its_end():
    done = OPERATION | {"state": "succeeded", "machine": {"name": "t"}}
    client, script = scripted(
        httpx.Response(200, json=OPERATION | {"phase": "launching"}),
        httpx.Response(200, json=done),
    )
    assert client.settle(OPERATION) == {"name": "t"}
    assert script.requests[0].url.params["wait"] == "25s"


def test_a_failed_operation_raises_with_its_error():
    error = {"code": "start_failed", "message": "gave up", "retryable": True,
             "retryAfterSeconds": None}  # fmt: skip
    client, _ = scripted(
        httpx.Response(200, json=OPERATION | {"state": "failed", "error": error})
    )
    with pytest.raises(HostboxError) as caught:
        client.wait(OPERATION)
    assert caught.value.error == error | {"requestId": None, "operationId": "op_1"}
    assert caught.value.retryable is True


def test_settle_gives_back_a_running_operation_at_the_end_of_the_wait():
    client, _ = scripted(httpx.Response(200, json=OPERATION))
    assert client.settle(OPERATION, seconds=0) == OPERATION


def test_settle_passes_a_machine_through():
    client, script = scripted(httpx.Response(200, json={}))
    assert client.settle({"name": "t", "state": "running"})["name"] == "t"
    assert script.requests == []


def test_machines_reads_every_page_and_sends_the_filters():
    client, script = scripted(
        httpx.Response(200, json={"machines": [{"id": "a"}], "nextCursor": "a"}),
        httpx.Response(200, json={"machines": [{"id": "b"}], "nextCursor": None}),
    )
    rows = client.machines(state="running", metadata=[("k", "v:w")])
    assert [m["id"] for m in rows] == ["a", "b"]
    assert script.requests[0].url.params.get_list("metadata") == ["k:v:w"]
    assert script.requests[1].url.params["cursor"] == "a"
    assert script.requests[1].url.params["state"] == "running"


def test_delete_names_the_machine_it_confirms():
    client, script = scripted(httpx.Response(202, json=OPERATION))
    client.delete("a/b", confirm="a/b")
    assert script.requests[0].headers["x-confirm-delete"] == "a/b"
    assert script.requests[0].url.raw_path == b"/v1/machines/a%2Fb"


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("http://127.0.0.1:50123", "127.0.0.1:50123"),
        ("http://localhost:50123", "127.0.0.1:50123"),
        ("https://box.tail.ts.net", "box.tail.ts.net"),
    ],
)
def test_a_loopback_url_sends_the_host_hostboxd_checks(url, host):
    script = Script(httpx.Response(200, json={}))
    Client(url, "hbo_t", transport=script).host()
    assert script.requests[0].headers["host"] == host
    assert script.requests[0].headers["authorization"] == "Bearer hbo_t"


def test_from_env_reads_the_environment_then_the_token_file(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOSTBOX_URL", raising=False)
    monkeypatch.delenv("HOSTBOX_TOKEN", raising=False)
    assert (Client.from_env().url, Client.from_env().token) == (URL, None)
    (tmp_path / ".hostbox").mkdir()
    (tmp_path / ".hostbox/token").write_text("hbo_file\n")
    assert Client.from_env().token is None
    (tmp_path / ".hostbox/hostboxd.pid").write_text("42")
    (tmp_path / ".hostbox/hostboxd.url").write_text(URL)
    monkeypatch.setattr(module, "holder", lambda _: 42)
    assert Client.from_env().token == "hbo_file"
    monkeypatch.setenv("HOSTBOX_TOKEN", "hbo_env")
    monkeypatch.setenv("HOSTBOX_URL", "http://127.0.0.1:1")
    assert (Client.from_env().url, Client.from_env().token) == (
        "http://127.0.0.1:1", "hbo_env",
    )  # fmt: skip


def test_the_token_of_a_hostboxd_at_another_port_goes_to_that_port(
    monkeypatch, tmp_path
):
    for name in ("HOSTBOX_URL", "HOSTBOX_TOKEN", "HOSTBOX_HOST"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".hostbox").mkdir()
    (tmp_path / ".hostbox/token").write_text("hbo_file\n")
    (tmp_path / ".hostbox/hostboxd.pid").write_text("42")
    (tmp_path / ".hostbox/hostboxd.url").write_text("http://127.0.0.1:8931")
    monkeypatch.setattr(module, "holder", lambda _: 42)
    assert Client.from_env().url == "http://127.0.0.1:8931"
    monkeypatch.setenv("HOSTBOX_TOKEN", "hba_given")
    assert Client.from_env().url == URL


def test_a_proxy_in_the_environment_never_sees_the_token(monkeypatch):
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    assert Client(URL, "hbo_t")._http._mounts == {}


@pytest.mark.parametrize("token", ["hbo_secret\n", " hbo_secret "])
def test_a_token_from_the_environment_loses_its_whitespace(token, monkeypatch):
    monkeypatch.setenv("HOSTBOX_TOKEN", token)
    assert module.Client.from_env().token == "hbo_secret"


def test_a_token_http_refuses_is_never_echoed():
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        client = Client(f"http://127.0.0.1:{port}", "hbo_sec\nret")
        with pytest.raises(HostboxError) as refused:
            client.healthz()
    assert "sec" not in refused.value.message
    assert refused.value.code == "bad_request"


def test_a_success_with_no_body_answers_empty(served):
    client = Client(URL, "hbo_t", transport=served)
    client.settle(client.create({"name": "t"}))
    path = "/v1/machines/t/activity-leases/job"
    assert client.request("PUT", path)["leaseId"] == "job"
    assert client.request("DELETE", path) == {}


def test_an_empty_machine_is_sent_so_the_host_refuses_it():
    script = Script(refusal(400, "bad_request"))
    client = Client(URL, None, transport=script)
    with pytest.raises(HostboxError):
        client.pair("ABCD-EFGH", "")
    assert json.loads(script.requests[0].content)["machineId"] == ""


def refused_connect():
    dropped = httpx.ConnectError("refused")
    dropped.__cause__ = ConnectionRefusedError(ECONNREFUSED, "Connection refused")
    return dropped


def on_a_mac(*answers):
    client, script = scripted(*answers)
    client.lima = "hostbox"
    return client, script


def test_only_a_refused_connect_says_the_vm_is_stopped(slept):
    answer = httpx.Response(200, json={})
    client, script = on_a_mac(httpx.ConnectError("no buffer"), answer)
    assert client.machine("t") == {}
    assert len(script.requests) == 2
    client, script = on_a_mac(refused_connect())
    with pytest.raises(HostboxError) as caught:
        client.machine("t")
    assert len(script.requests) == 1 and "is stopped" in caught.value.message


@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.wait_events(None, None, 1),
        lambda c: list(c.exec_events("t", {"cmd": "true"})),
        lambda c: c.file_bytes("t", "/data/a").__enter__(),
    ],
)
def test_a_stream_names_a_stopped_vm_and_tells_nobody_to_call_again(call):
    client, _ = on_a_mac(refused_connect())
    with pytest.raises(HostboxError) as caught:
        call(client)
    assert "virtual machine hostbox is stopped" in caught.value.message
    assert caught.value.retryable is False
    client, _ = scripted(refused_connect())
    with pytest.raises(HostboxError) as caught:
        call(client)
    # Nothing took the connection, so nothing ran, and it is safe to try again.
    assert "cannot reach hostboxd" in caught.value.message and caught.value.retryable
