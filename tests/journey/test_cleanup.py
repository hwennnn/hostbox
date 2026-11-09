import json

import httpx
import pytest
from journey import run


def server(create: dict, failed: bool, calls: list[tuple[str, dict]]):
    answers = {
        "create_machine": (create, failed),
        "exec": (refusal("machine_not_running", None), True),
        "get_operation": ({"id": "op_1", "machineId": "m_1", "state": "failed"}, False),
        "delete_machine": ({"deleted": True}, False),
    }

    def handle(request: httpx.Request) -> httpx.Response:
        message = json.loads(request.content)
        if "id" not in message:
            return httpx.Response(202)
        if message["method"] == "initialize":
            hello = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "hostbox"}}
            return httpx.Response(200, json={"id": message["id"], "result": hello})
        name, arguments = message["params"]["name"], message["params"]["arguments"]
        calls.append((name, arguments))
        value, error = answers[name]
        content = [{"type": "text", "text": json.dumps(value)}]
        result = {"content": content, "isError": error}
        return httpx.Response(200, json={"id": message["id"], "result": result})

    return httpx.MockTransport(handle)


def refusal(code: str, operation: str | None) -> dict:
    return {
        "code": code, "message": code, "requestId": None, "retryable": False,
        "retryAfterSeconds": None, "operationId": operation, "next": "",
    }  # fmt: skip


@pytest.mark.parametrize("code", ["start_failed", "disk_failed"])
def test_a_create_that_fails_after_making_the_machine_still_deletes_it(code):
    calls = []
    transport = server(refusal(code, "op_1"), True, calls)
    with pytest.raises(AssertionError, match=code):
        run("http://hostbox.test/mcp", "hba_x", transport)
    assert calls[1:] == [
        ("get_operation", {"operation": "op_1"}),
        ("delete_machine", {"machine": "m_1", "confirm": "m_1"}),
    ]


def test_a_create_refused_before_any_operation_deletes_nothing():
    calls = []
    transport = server(refusal("name_taken", None), True, calls)
    with pytest.raises(AssertionError, match="name_taken"):
        run("http://hostbox.test/mcp", "hba_x", transport)
    assert [name for name, _ in calls] == ["create_machine"]


def test_a_step_that_fails_after_a_create_deletes_the_machine_by_its_id():
    calls = []
    transport = server({"id": "m_1", "name": "demo", "state": "running"}, False, calls)
    with pytest.raises(AssertionError, match="machine_not_running"):
        run("http://hostbox.test/mcp", "hba_x", transport)
    assert calls[-1] == ("delete_machine", {"machine": "m_1", "confirm": "m_1"})
