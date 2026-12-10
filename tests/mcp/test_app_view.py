"""The screen inside a chat, as an MCP App: only for a client that asks for it."""

import re

from test_remote import mint, remote
from test_revisions import META, legacy, modern

VIEW, MIME = "ui://hostbox/screen", "text/html;profile=mcp-app"
UI = {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": [MIME]}}}
LINKED = dict.fromkeys(["desktop_start", "desktop_view"], {"ui": {"resourceUri": VIEW}})


def linked(answer: dict) -> dict:
    return {t["name"]: t["_meta"] for t in answer["result"]["tools"] if "_meta" in t}


def check_the_view(answer: dict) -> None:
    [content] = answer["result"]["contents"]
    assert (content["uri"], content["mimeType"]) == (VIEW, MIME)
    assert content["_meta"] == {"ui": {"prefersBorder": True}}, "no domain is declared"
    page = content["text"]
    assert page.startswith("<!DOCTYPE html>") and "ui/initialize" in page
    assert not re.search(r"\b(src|href)=|https?://|@import|url\(", page), "it fetches"


def test_hostbox_mcp_offers_the_view_only_to_a_client_that_asks_for_it(offline):
    said = offline.ask("initialize", protocolVersion="2025-06-18", capabilities=UI)
    assert said["result"]["capabilities"] == {
        "tools": {}, "resources": {}, "extensions": {"io.modelcontextprotocol/ui": {}}
    }  # fmt: skip
    assert linked(offline.ask("tools/list")) == LINKED
    [listed] = offline.ask("resources/list")["result"]["resources"]
    assert (listed["uri"], listed["mimeType"]) == (VIEW, MIME)
    check_the_view(offline.ask("resources/read", uri=VIEW))
    assert offline.ask("resources/read", uri="ui://x")["error"]["code"] == -32002
    for capabilities in ({}, {"extensions": {"io.modelcontextprotocol/ui": {}}}):
        said = offline.ask("initialize", protocolVersion="2025-06-18",
                           capabilities=capabilities)  # fmt: skip
        assert said["result"]["capabilities"] == {"tools": {}}
        assert linked(offline.ask("tools/list")) == {}
        for method in ("resources/list", "resources/read"):
            assert offline.ask(method, uri=VIEW)["error"]["code"] == -32601


def test_a_2026_07_28_request_asks_for_the_view_in_its_own_capabilities(hostbox):
    http, asked = remote(hostbox, mint(hostbox)), {f"{META}clientCapabilities": UI}
    said = modern(http, "server/discover", meta=asked)[1]["result"]["capabilities"]
    assert "resources" in said
    assert linked(modern(http, "tools/list", meta=asked)[1]) == LINKED
    status, read = modern(http, "resources/read", meta=asked, uri=VIEW)
    assert status == 200 and read["result"]["resultType"] == "complete"
    check_the_view(read)
    assert linked(modern(http, "tools/list")[1]) == {}
    said = modern(http, "server/discover")[1]["result"]["capabilities"]
    assert said == {"tools": {}}
    status, refused = modern(http, "resources/read", uri=VIEW)
    assert (status, refused["error"]["code"]) == (404, -32601)


def test_an_older_client_over_http_gets_no_view_since_nothing_is_remembered(hostbox):
    http = remote(hostbox, mint(hostbox))
    asked = {"protocolVersion": "2025-06-18", "capabilities": UI, "clientInfo": {}}
    said = legacy(http, "initialize", **asked)[1]["result"]["capabilities"]
    assert said == {"tools": {}}
    assert linked(legacy(http, "tools/list", version="2025-06-18")[1]) == {}

