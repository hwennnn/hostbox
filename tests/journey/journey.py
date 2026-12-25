"""The first run a stranger makes: an address, an agent token, and MCP over HTTP.

The README's quick start lists these steps, and tests/repo/test_first_run.py keeps
the two equal."""

import json
import os
from contextlib import suppress
from time import monotonic

import httpx

ADDRESS, TOKEN = "HOSTBOX_JOURNEY_ADDRESS", "HOSTBOX_JOURNEY_TOKEN"
PROTOCOL = "2025-06-18"
STEPS = (
    ("create_machine", {"name": "demo"}),
    ("exec", {"machine": "demo", "cmd": "echo hello"}),
    ("delete_machine", {"machine": "demo", "confirm": "demo"}),
)


def post(http: httpx.Client, address: str, message: dict) -> dict | None:
    answer = http.post(address, json={"jsonrpc": "2.0"} | message)
    assert answer.status_code in (200, 202), (answer.status_code, answer.text)
    return answer.json() if answer.status_code == 200 else None


def initialize(http: httpx.Client, address: str) -> dict:
    hello = {"protocolVersion": PROTOCOL, "capabilities": {}}
    hello |= {"clientInfo": {"name": "first-run", "version": "1"}}
    answer = post(http, address, {"id": 1, "method": "initialize", "params": hello})
    assert answer and "result" in answer, answer
    http.headers["MCP-Protocol-Version"] = answer["result"]["protocolVersion"]
    post(http, address, {"method": "notifications/initialized"})
    return answer["result"]


def tool(http: httpx.Client, address: str, name: str, arguments: dict) -> tuple:
    params = {"name": name, "arguments": arguments}
    answer = post(http, address, {"id": 2, "method": "tools/call", "params": params})
    assert answer and "result" in answer, answer
    text = answer["result"]["content"][0]["text"]
    return answer["result"]["isError"], text


def call(http: httpx.Client, address: str, name: str, arguments: dict) -> dict:
    failed, text = tool(http, address, name, arguments)
    assert not failed, f"{name}: {text}"
    return json.loads(text)


def create(http: httpx.Client, address: str, arguments: dict, made: dict) -> dict:
    """Puts the id of the machine the create made in made. A create that fails after
    its operation began, as start_failed or disk_failed, still made one; a refusal
    before that names no operation and made none."""
    failed, text = tool(http, address, "create_machine", arguments)
    answer = json.loads(text)
    if not failed:
        made["id"] = answer.get("machineId", answer["id"])
        return answer
    with suppress(Exception):
        if operation := answer["operationId"]:
            asked = {"operation": operation}
            made["id"] = call(http, address, "get_operation", asked)["machineId"]
    raise AssertionError(f"create_machine: {text}")


def run(
    address: str, token: str, transport: httpx.BaseTransport | None = None
) -> tuple[dict, list[tuple[str, int]]]:
    """Each step's answer and how long it took, in milliseconds: connecting is
    `initialize`, then each call in STEPS. A machine the journey made is deleted
    even when a later step fails."""
    answers, timings, made = {}, [], {}
    headers = {"Authorization": f"Bearer {token}"}
    headers |= {"Accept": "application/json, text/event-stream"}
    with httpx.Client(headers=headers, timeout=180, transport=transport) as http:
        try:
            for name, arguments in (("initialize", {}), *STEPS):
                start = monotonic()
                if name == "initialize":
                    answers[name] = initialize(http, address)
                elif name == "create_machine":
                    answers[name] = create(http, address, arguments, made)
                else:
                    answers[name] = call(http, address, name, arguments)
                timings.append((name, round((monotonic() - start) * 1000)))
        finally:
            if "id" in made and "delete_machine" not in answers:
                with suppress(Exception):
                    gone = {"machine": made["id"], "confirm": made["id"]}
                    call(http, address, "delete_machine", gone)
            report(timings)
    return answers, timings


def report(timings: list[tuple[str, int]]) -> None:
    rows = ["| First run over MCP | ms |", "|---|---|"]
    rows += [f"| `{name}` | {ms} |" for name, ms in timings]
    rows.append(f"| total | {sum(ms for _, ms in timings)} |")
    table = "\n".join(rows) + "\n"
    print(table)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as file:
            file.write(table)
