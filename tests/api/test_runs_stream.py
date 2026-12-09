"""A batch's ends as a stream: api.md, Runs."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack

import httpx
import pytest
from test_runs import ended, running, runs, runtime  # noqa: F401
from test_start_on_boot import hostboxd

from hostbox.api import limits
from hostbox.client.client import Client
from hostbox.runtime.fake import COUNTER


def stream(client, id, last=None, most=None):
    """The blocks the stream sends, up to its close or the most-th run's end."""
    headers = {"Authorization": f"Bearer {client.token}"}
    if last is not None:
        headers["Last-Event-ID"] = str(last)
    sent, path = [], f"{client.url}/v1/runs/{id}/events"
    with httpx.stream("GET", path, headers=headers, timeout=30) as response:
        if response.status_code != 200:
            return response.status_code, json.loads(response.read())["error"]["code"]
        assert response.headers["content-type"].startswith("text/event-stream")
        block = {}
        for line in response.iter_lines():
            if line:
                name, _, value = line.partition(": ")
                block[name] = value
                continue
            if "event" in block:
                data = json.loads(block["data"])
                sent.append((block.get("id"), block["event"], data))
                if block["event"] == "ended" or len(sent) == most:
                    return sent
            block = {}
    raise AssertionError(f"the stream closed first, after {sent}")


def test_each_end_comes_once_in_end_order_then_the_close(store, runtime):  # noqa: F811
    with hostboxd(store, runtime, slots=2) as client:
        sent = runs(client, argv=["sh", "-c", "echo $X"], inputs=[{"X": "a"}] * 5)
        said = stream(client, sent["id"])
        done = ended(client, sent["id"])
        *ends, (no_id, close, batch) = said
        assert (no_id, close) == (None, "ended")
        assert batch["state"] == "ended" and batch["counts"] == done["counts"]
        assert "runs" not in batch
        assert [(id, kind) for id, kind, _ in ends] == [
            (str(n), "run") for n in range(1, 6)
        ]  # fmt: skip
        assert sorted(r["index"] for _, _, r in ends) == [0, 1, 2, 3, 4]
        shown = {r["index"]: r for _, _, r in ends}
        assert shown == {r["index"]: r for r in done["runs"]}
        assert all("stdout" not in r and "stderr" not in r for _, _, r in ends)
        at = [r["endedAt"] for _, _, r in ends]
        assert at == sorted(at)


def test_a_dropped_stream_resumes_after_its_last_id(store, runtime):  # noqa: F811
    with hostboxd(store, runtime, slots=2) as client:
        sent = runs(client, argv=["true"], inputs=[{}] * 5)
        first = stream(client, sent["id"], most=2)
        rest = stream(client, sent["id"], last=first[-1][0])
        assert [id for id, *_ in first + rest] == ["1", "2", "3", "4", "5", None]
        indexes = [r["index"] for _, kind, r in first + rest if kind == "run"]
        assert sorted(indexes) == [0, 1, 2, 3, 4]
        assert stream(client, sent["id"], last="x") == (400, "bad_request")


def test_a_late_connect_gets_every_end_then_the_close(store, runtime):  # noqa: F811
    with hostboxd(store, runtime) as client:
        sent = runs(client, argv=["true"], inputs=[{}] * 3)
        ended(client, sent["id"])
        said = stream(client, sent["id"])
        assert [(id, kind) for id, kind, _ in said] == [
            ("1", "run"), ("2", "run"), ("3", "run"), (None, "ended")
        ]  # fmt: skip
        assert [kind for _, kind, _ in stream(client, sent["id"], last=3)] == ["ended"]


def test_another_tokens_batch_is_not_found(store, runtime):  # noqa: F811
    with hostboxd(store, runtime) as client:
        agent = Client(client.url, client.create_token({"name": "a"})["token"])
        other = Client(client.url, client.create_token({"name": "b"})["token"])
        sent = runs(agent, argv=["true"], inputs=[{}])
        assert stream(other, sent["id"]) == (404, "not_found")
        assert stream(client, "bt_none") == (404, "not_found")
        assert [kind for _, kind, _ in stream(agent, sent["id"])] == ["run", "ended"]


def test_a_cancels_ends_arrive_on_an_open_stream(store, runtime):  # noqa: F811
    with hostboxd(store, runtime, slots=2) as client:
        sent = runs(client, cmd=COUNTER, timeoutSeconds=600, inputs=[{}] * 5)
        running(client, 2)
        with ThreadPoolExecutor(1) as pool:
            said = pool.submit(stream, client, sent["id"])
            client.request("DELETE", f"/v1/runs/{sent['id']}")
            said = said.result(timeout=60)
        ends = [r for _, kind, r in said if kind == "run"]
        assert [id for id, *_ in said] == ["1", "2", "3", "4", "5", None]
        assert [r["state"] for r in ends] == ["cancelled"] * 5
        assert sorted(r["index"] for r in ends) == [0, 1, 2, 3, 4]
        assert said[-1][2]["cancelledAt"]


@pytest.mark.parametrize("given", ["-1", "1" * 19])
def test_a_last_event_id_that_is_no_end_is_refused(store, runtime, given):  # noqa: F811
    with hostboxd(store, runtime) as client:
        sent = runs(client, argv=["true"], inputs=[{}])
        assert stream(client, sent["id"], last=given) == (400, "bad_request")


def test_open_streams_hold_no_call_in_flight(store, runtime):  # noqa: F811
    with hostboxd(store, runtime) as client:
        agent = Client(client.url, client.create_token({"name": "a"})["token"])
        sent = runs(agent, cmd=COUNTER, timeoutSeconds=600, inputs=[{}])
        path = f"{client.url}/v1/runs/{sent['id']}/events"
        headers = {"Authorization": f"Bearer {agent.token}"}
        with ExitStack() as held:
            for _ in range(limits.IN_FLIGHT + 1):
                opened = held.enter_context(httpx.stream("GET", path, headers=headers))
                assert opened.status_code == 200
            assert agent.request("GET", f"/v1/runs/{sent['id']}")
        agent.request("DELETE", f"/v1/runs/{sent['id']}")
