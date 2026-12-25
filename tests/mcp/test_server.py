import json

from cli_rig import Rig
from mcp_agent import Agent


def test_initialize_offers_tools_and_keeps_a_version_it_speaks(offline):
    answer = offline.ask("initialize", protocolVersion="2025-06-18", capabilities={})
    result = answer["result"]
    assert (answer["jsonrpc"], result["protocolVersion"]) == ("2.0", "2025-06-18")
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"] == {"name": "hostbox", "version": "0.1.0"}


def test_initialize_offers_its_own_version_for_one_it_does_not_speak(offline):
    result = offline.ask("initialize", protocolVersion="1999-01-01")["result"]
    assert result["protocolVersion"] == "2025-11-25"


def test_ping_answers_empty(offline):
    assert offline.ask("ping")["result"] == {}


def test_a_notification_gets_no_answer(offline):
    offline.write(b'{"jsonrpc": "2.0", "method": "notifications/initialized"}')
    assert offline.ask("ping")["id"] == offline.last_id


def test_unknown_method_is_refused(offline):
    assert offline.ask("resources/list")["error"]["code"] == -32601


def test_bad_lines_are_refused_and_the_server_goes_on(offline):
    for raw, code in ((b"{nope", -32700), (b"\xff", -32700), (b"[1]", -32600)):
        offline.write(raw)
        answer = json.loads(offline.line())
        assert (answer["id"], answer["error"]["code"]) == (None, code)
    offline.write(b"")
    assert offline.ask("ping")["result"] == {}


def test_malformed_requests_are_refused(offline):
    offline.write(b'{"jsonrpc": "2.0", "id": 7}')
    assert json.loads(offline.line())["error"]["code"] == -32600
    offline.write(b'{"jsonrpc": "2.0", "id": 8, "method": "ping", "params": 1}')
    assert json.loads(offline.line())["error"]["code"] == -32602


def test_unknown_tool_is_a_protocol_error(offline):
    answer = offline.ask("tools/call", name="format_disk", arguments={})
    assert answer["error"]["code"] == -32602
    assert "format_disk" in answer["error"]["message"]
    assert offline.ask("tools/call", name=[])["error"]["code"] == -32602


def test_arguments_must_be_an_object(offline):
    answer = offline.ask("tools/call", name="get_host", arguments=[])
    assert answer["error"]["code"] == -32602


def test_tool_answers_the_api_as_json_text(agent):
    host = agent.tool("get_host")
    assert host["runtime"]["kind"] == "fake"
    assert host["pool"]["maxInstances"] > 0


def test_an_unreachable_hostboxd_is_a_tool_error_not_a_crash(offline):
    refusal = offline.refusal("get_host")
    assert refusal["code"] == "host_unavailable"
    assert offline.ask("ping")["result"] == {}


def test_end_of_input_ends_the_server_cleanly(offline):
    assert offline.close() == 0


def test_a_call_still_running_at_end_of_input_gets_its_answer(tmp_path):
    late = Agent(Rig(tmp_path).env())
    id = late.send("tools/call", name="get_host", arguments={})
    assert late.close() == 0
    assert late.answer(id)["result"]["isError"]
