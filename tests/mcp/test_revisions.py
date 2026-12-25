import base64
import json

from test_remote import mint, remote

from hostbox.mcp.server import PROTOCOLS

MODERN = "2026-07-28"
META = "io.modelcontextprotocol/"


def modern(http, method, version=MODERN, headers=None, meta=None, **params):
    """One request the way a 2026-07-28 client sends it: the version and the
    capabilities in params._meta, mirrored into the headers."""
    meta = {f"{META}protocolVersion": version, f"{META}clientCapabilities": {}} | (
        meta or {}
    )
    sent = {"MCP-Protocol-Version": version, "Mcp-Method": method}
    if "name" in params or "uri" in params:
        sent["Mcp-Name"] = params.get("name", params.get("uri"))
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    body["params"]["_meta"] = {k: v for k, v in meta.items() if v is not None}
    sent = {k: v for k, v in (sent | (headers or {})).items() if v is not None}
    return post(http, body, sent)


def post(http, body, headers=None):
    response = http.post("/mcp", json=body, headers=headers)
    return response.status_code, response.json()


def legacy(http, method, version=None, **params):
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return post(http, body, {"MCP-Protocol-Version": version} if version else {})


def refused(*args, ask=None, **params):
    status, answer = (ask or modern)(*args, **params)
    return status, answer["error"]["code"]


def outcome(answer):
    result = answer["result"]
    assert result["resultType"] == "complete", result
    assert result["_meta"][f"{META}serverInfo"]["name"] == "hostbox"
    return result["isError"], json.loads(result["content"][0]["text"])


def test_a_2026_07_28_client_works_with_no_initialize(hostbox):
    http = remote(hostbox, mint(hostbox))
    status, found = modern(http, "server/discover")
    assert status == 200 and found["result"]["supportedVersions"] == list(PROTOCOLS)
    assert found["result"]["capabilities"] == {"tools": {}}
    status, listed = modern(http, "tools/list")
    tools = listed["result"]
    assert status == 200 and tools["resultType"] == "complete"
    assert (tools["ttlMs"], tools["cacheScope"]) == (0, "private")
    assert "create_machine" in {tool["name"] for tool in tools["tools"]}
    call = {"name": "create_machine", "arguments": {"name": "new", "wait_seconds": 60}}
    failed, made = outcome(modern(http, "tools/call", **call)[1])
    assert not failed and made["state"] == "running", made
    call = {"name": "exec", "arguments": {"machine": "new", "cmd": "echo hi"}}
    failed, ran = outcome(modern(http, "tools/call", **call)[1])
    assert not failed and ran["guestOutput"]["stdout"] == "hi\n", ran
    call = {"name": "delete_machine", "arguments": {"machine": "new", "confirm": "new"}}
    assert outcome(modern(http, "tools/call", **call)[1]) == (False, {"deleted": True})


def test_a_version_it_does_not_speak_is_400_naming_those_it_does(hostbox):
    http = remote(hostbox, mint(hostbox))
    status, answer = modern(http, "tools/list", version="1999-01-01")
    assert (status, answer["id"], answer["error"]["code"]) == (400, 1, -32022)
    assert answer["error"]["data"] == {
        "supported": list(PROTOCOLS), "requested": "1999-01-01",
    }  # fmt: skip
    older = refused(http, "tools/list", version="1999-01-01", ask=legacy)
    assert older == (400, -32022)


def test_headers_that_disagree_with_the_body_are_400(hostbox):
    http = remote(hostbox, mint(hostbox))
    call = {"name": "list_machines", "arguments": {}}
    for wrong in (
        {"MCP-Protocol-Version": "2025-11-25"}, {"MCP-Protocol-Version": None},
        {"Mcp-Method": "tools/list"}, {"Mcp-Method": None},
        {"Mcp-Name": "get_machine"}, {"Mcp-Name": None},
        {"Mcp-Name": "=?base64?bm90IGJhc2U2NA?="},
    ):  # fmt: skip
        assert refused(http, "tools/call", headers=wrong, **call) == (400, -32020)
    named = "=?base64?" + base64.b64encode(b"list_machines").decode() + "?="
    status, answer = modern(http, "tools/call", headers={"Mcp-Name": named}, **call)
    assert status == 200 and not answer["result"]["isError"], answer


def test_a_named_method_needs_mcp_name_even_where_it_is_not_served(hostbox):
    http = remote(hostbox, mint(hostbox))
    assert refused(http, "tools/call", arguments={}) == (400, -32020)
    coded = {"Mcp-Name": "=?base64?aG9zdGJveDovL2E=?="}
    for method, field in (("resources/read", "uri"), ("prompts/get", "name")):
        sent = {field: "hostbox://a"}
        bad = {"Mcp-Name": b"=?base64?\xe9?="}  # not even ASCII: still a mismatch
        for wrong in ({"Mcp-Name": None}, {"Mcp-Name": "hostbox://b"}, bad):
            assert refused(http, method, headers=wrong, **sent) == (400, -32020)
        assert refused(http, method, headers={"Mcp-Name": "a"}) == (400, -32020), method
        assert refused(http, method, headers=coded, **sent) == (404, -32601), method


def test_a_malformed_2026_07_28_request_is_400(hostbox):
    http = remote(hostbox, mint(hostbox))
    meta = {f"{META}protocolVersion": MODERN, f"{META}clientCapabilities": {}}
    headers = {"MCP-Protocol-Version": MODERN, "Mcp-Method": "tools/list"}
    for body, code in (
        ({"method": "tools/list", "params": []}, -32602),
        ({"params": {"_meta": meta}}, -32600),
    ):  # fmt: skip
        sent = {"jsonrpc": "2.0", "id": 1} | body
        assert refused(http, sent, headers, ask=post) == (400, code)
    for call in ({"name": "no_such_tool"}, {"name": "list_machines", "arguments": []}):
        assert refused(http, "tools/call", **call) == (400, -32602), call
    sent = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": []}
    assert refused(http, sent, ask=post) == (200, -32602)


def test_either_the_header_or_the_body_naming_2026_07_28_makes_it_2026_07_28(hostbox):
    http = remote(hostbox, mint(hostbox))
    older = {f"{META}protocolVersion": "2025-06-18"}
    for headers in ({}, {"Mcp-Method": "tools/call"}):
        assert refused(http, "tools/list", headers=headers, meta=older) == (400, -32020)
    for header in (None, "2025-06-18"):
        sent = {"MCP-Protocol-Version": header}
        assert refused(http, "tools/list", headers=sent) == (400, -32020), header


def test_an_older_version_in_the_body_must_agree_with_the_header(hostbox):
    http = remote(hostbox, mint(hostbox))
    older = {f"{META}protocolVersion": "2025-06-18"}
    for header, code in (("2025-11-25", -32020), ("1999-01-01", -32022)):
        sent = {"MCP-Protocol-Version": header}
        assert refused(http, "tools/list", headers=sent, meta=older) == (400, code)
    sent = {"MCP-Protocol-Version": "2025-06-18"}
    status, answer = modern(http, "tools/list", headers=sent, meta=older)
    assert status == 200 and set(answer["result"]) == {"tools"}, answer


def test_a_2026_07_28_request_missing_its_metadata_is_400(hostbox):
    http = remote(hostbox, mint(hostbox))
    bare = {f"{META}clientCapabilities": None}
    assert refused(http, "tools/list", meta=bare) == (400, -32602)
    assert refused(http, "tools/list", version=MODERN, ask=legacy) == (400, -32602)


def test_a_method_2026_07_28_lacks_is_404(hostbox):
    http = remote(hostbox, mint(hostbox))
    for gone in ("initialize", "ping", "resources/list"):
        assert refused(http, gone) == (404, -32601), gone


def test_a_2025_06_18_client_initializes_and_works_as_before(hostbox):
    http = remote(hostbox, mint(hostbox))
    asked = {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {}}
    status, answer = legacy(http, "initialize", **asked)
    assert status == 200 and answer["result"]["protocolVersion"] == "2025-06-18"
    assert "resultType" not in answer["result"]
    assert legacy(http, "ping", version="2025-06-18") == (
        200, {"jsonrpc": "2.0", "id": 1, "result": {}},
    )  # fmt: skip
    status, listed = legacy(http, "tools/list", version="2025-06-18")
    assert status == 200 and set(listed["result"]) == {"tools"}
    call = {"name": "list_machines", "arguments": {}}
    status, called = legacy(http, "tools/call", version="2025-06-18", **call)
    assert status == 200 and set(called["result"]) == {"content", "isError"}
    status, answer = legacy(http, "resources/list", version="2025-06-18")
    assert (status, answer["error"]["code"]) == (200, -32601)


def test_initialize_asking_for_2026_07_28_gets_the_newest_revision_with_it(hostbox):
    http = remote(hostbox, mint(hostbox))
    asked = {"protocolVersion": MODERN, "capabilities": {}, "clientInfo": {}}
    status, answer = legacy(http, "initialize", **asked)
    assert status == 200 and answer["result"]["protocolVersion"] == "2025-11-25"


def test_hostbox_mcp_on_stdio_answers_2026_07_28_with_no_headers(offline):
    meta = {f"{META}protocolVersion": MODERN, f"{META}clientCapabilities": {}}
    result = offline.ask("server/discover", _meta=meta)["result"]
    assert result["supportedVersions"][0] == MODERN
    assert offline.ask("ping", _meta=meta)["error"]["code"] == -32601
