import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep

import httpx
import pytest
from hostbox_sdk import Hostbox, HostboxError, HostUnavailable

README = Path(__file__).parents[1] / "README.md"


def count(hb):
    return len(hb.http.get("/v1/machines").json()["machines"])


def test_the_readme_example_runs(hb, capsys):
    (example,) = re.findall(r"```python\n(.*?)```", README.read_text(), re.S)
    exec(compile(example, str(README), "exec"), {})
    assert capsys.readouterr().out == "0 hello\n"
    assert count(hb) == 0


def test_a_create_returns_a_ready_machine_and_a_key_makes_one(hb):
    machine = hb.create(name="t", metadata={"k": "v"})
    assert (machine.name, machine.state) == ("t", "running")
    assert machine.data["runtime"]["ready"] is True
    assert hb.get("t").id == machine.id
    assert hb.create(desired_state="stopped").state == "stopped"
    first = hb.create(name="u", idempotency_key="once")
    assert hb.create(name="u", idempotency_key="once").id == first.id
    assert count(hb) == 3


def test_exec_answers_the_code_the_output_and_whether_it_was_cut(hb):
    machine = hb.create()
    done = machine.exec(["cat", "/data/nope"])
    assert (done.exit_code, done.stdout, done.truncated) == (1, "", False)
    assert "No such file" in done.stderr
    assert machine.exec(["head", "-c", "2M", "/dev/zero"]).truncated is True


def test_a_create_whose_answer_was_lost_is_sent_again_and_makes_one(server):
    lost = []

    class Losing(httpx.HTTPTransport):
        def handle_request(self, request):
            response = super().handle_request(request)
            if request.method == "POST" and not lost:
                lost.append(response.read())
                raise httpx.ReadError("the answer was lost", request=request)
            return response

    with Hostbox(server.url, "hbo_t", transport=Losing()) as hb:
        assert hb.create(name="t").name == "t"
        assert len(lost) == 1 and count(hb) == 1


class CutOff(httpx.HTTPTransport):
    """Answers each POST with its real headers and a body that breaks."""

    def __init__(self, cut: int) -> None:
        super().__init__()
        self.cut, self.keys = cut, []

    def handle_request(self, request):
        response = super().handle_request(request)
        if request.method != "POST":
            return response
        self.keys.append(request.headers.get("idempotency-key"))
        if len(self.keys) > self.cut:
            return response
        response.close()
        return httpx.Response(response.status_code, headers=response.headers,
                              stream=Broken())  # fmt: skip


class Broken(httpx.SyncByteStream):
    def __iter__(self):
        raise httpx.ReadError("terminated")


def test_a_body_lost_after_the_headers_is_sent_again_only_under_a_key(server):
    with Hostbox(server.url, "hbo_t", transport=(cut := CutOff(1))) as hb:
        assert (hb.create(name="t").name, count(hb)) == ("t", 1)
        assert len(cut.keys) == 2 and cut.keys[0] == cut.keys[1]
        machine, cut.cut, cut.keys = hb.get("t"), 99, []
        with pytest.raises(HostUnavailable) as lost:
            machine.exec("true")
        assert not lost.value.retryable and cut.keys == [None]


def test_it_reads_no_token_it_was_not_given(server, monkeypatch, tmp_path):
    (tmp_path / ".hostbox").mkdir()
    (tmp_path / ".hostbox" / "token").write_text("hbo_t")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HOSTBOX_TOKEN", raising=False)
    monkeypatch.setenv("HOSTBOX_URL", server.url)
    with Hostbox() as hb, pytest.raises(HostboxError) as refused:
        hb.get("t")
    error, said = refused.value, ("missing_key", 401, "req_")
    assert (error.code, error.status, error.request_id[:4]) == said


def test_a_failed_operation_raises_its_code_with_its_operation(hb):
    for name in "ab":
        hb.create(name=name, mem_mib=2048)
    with ThreadPoolExecutor(1) as pool:
        waiting, deadline = pool.submit(hb.create, name="c"), monotonic() + 10
        while hb.http.get("/v1/machines/c").status_code == 404:
            assert monotonic() < deadline
            sleep(0.05)
        hb.get("c").delete()
        with pytest.raises(HostboxError) as caught:
            waiting.result()
    error, said = caught.value, ("superseded", "op_", "req_")
    assert (error.code, error.operation_id[:3], error.request_id[:4]) == said
