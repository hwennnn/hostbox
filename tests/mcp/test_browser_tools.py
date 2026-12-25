import json

from test_desktop_tools import owner

from hostbox.client.client import Client


def test_an_agent_reads_a_page_by_reference_and_clicks_one(hostbox, agent):
    agent.tool("create_machine", name="d", templateId="desktop")
    off = agent.refusal("browser_snapshot", machine="d")
    assert off["code"] == "desktop_not_running" and "desktop_start" in off["next"]
    agent.tool("desktop_start", machine="d")
    page = agent.tool("browser_snapshot", machine="d")
    assert (page["url"], page["title"]) == ("https://example.test/signin", "Sign in")
    assert '- textbox [e2] (password)\n' in page["snapshot"]
    assert agent.tool("browser_click", machine="d", ref="e3") == {"ok": True}
    after = agent.tool("browser_snapshot", machine="d")
    assert after["title"] == "Home" and "[e4]" in after["snapshot"]
    gone = agent.refusal("browser_click", machine="d", ref="e3")
    assert (gone["code"], gone["retryable"]) == ("operation_conflict", False)
    assert "e3 names nothing on the page now" in gone["message"]
    assert gone["next"].startswith("Call browser_snapshot, then call browser_click")
    bad = agent.refusal("browser_click", machine="d", ref="#next")
    assert bad["code"] == "bad_request"
    boss = owner(hostbox)
    boss.desktop("d", {"action": "takeover"})
    for tool, more in (("browser_snapshot", {}), ("browser_click", {"ref": "e4"})):
        held = agent.refusal(tool, machine="d", **more)
        assert held["code"] == "control_held" and tool in held["next"]
    boss.desktop("d", {"action": "handback"})
    assert agent.tool("browser_click", machine="d", ref="e4") == {"ok": True}


def test_each_click_is_a_line_in_the_trail_and_a_snapshot_is_none(hostbox):
    boss = owner(hostbox)
    mine = Client(hostbox.url, boss.create_token({"name": "a"})["token"])
    made = mine.create({"name": "d", "templateId": "desktop"})
    mine.settle(made)
    mine.desktop("d", {"action": "start"})
    mine.request("GET", "/v1/machines/d/browser/snapshot")
    body = {"type": "click", "ref": "e1"}
    mine.request("POST", "/v1/machines/d/browser/actions", body=body)
    body = {"type": "type", "ref": "e2", "text": "hunter2"}
    mine.request("POST", "/v1/machines/d/browser/actions", body=body)
    trail = boss.request("GET", "/v1/audit", params={"token": "a"})["entries"]
    calls = [(e["call"], e["machineId"], e["status"]) for e in trail]
    click = "POST /v1/machines/{id}/browser/actions"
    assert calls[:2] == [(click, made["machineId"], 200)] * 2
    assert "hunter2" not in json.dumps(trail)
    assert not any("snapshot" in call for call, _, _ in calls)


def test_an_agent_types_into_a_field_by_reference_and_presses_a_key(hostbox, agent):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    for ref, text in (("e1", "me@example.test"), ("e2", "hunter2")):
        said = agent.tool("browser_type", machine="d", ref=ref, text=text)
        assert said == {"ok": True}
    page = agent.tool("browser_snapshot", machine="d")["snapshot"]
    assert '- textbox "Email" [e1]: "me@example.test"\n' in page
    assert "hunter2" not in page
    assert agent.tool("browser_press", machine="d", key="Enter") == {"ok": True}
    assert agent.refusal("browser_press", machine="d", key="ctrl+w")["code"] == (
        "bad_request")
    gone = agent.refusal("browser_type", machine="d", ref="e9", text="hunter2")
    assert gone["next"].startswith("Call browser_snapshot, then call browser_type")
    assert "hunter2" not in json.dumps(gone)
    boss = owner(hostbox)
    boss.desktop("d", {"action": "takeover"})
    for tool, more in (("browser_type", {"ref": "e1", "text": "x"}),
                       ("browser_press", {"key": "Tab"})):  # fmt: skip
        held = agent.refusal(tool, machine="d", **more)
        assert held["code"] == "control_held" and tool in held["next"]


def test_an_agent_opens_an_address_and_reads_the_open_tabs(hostbox, agent):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    page = agent.tool("browser_snapshot", machine="d")
    assert page["tabs"] == [{"id": "t1", "url": "https://example.test/signin",
                             "title": "Sign in", "current": True}]  # fmt: skip
    went = agent.tool("browser_navigate", machine="d", url="https://example.test/")
    assert went == {"url": "https://example.test/", "title": "Home", "loading": False}
    assert "[e4]" in agent.tool("browser_snapshot", machine="d")["snapshot"]
    slow = agent.tool("browser_navigate", machine="d", url="http://slow.test/")
    assert slow["loading"] is True
    no = agent.refusal("browser_navigate", machine="d", url="file:///etc/passwd")
    assert no["code"] == "bad_request" and "http" in no["message"]
    owner(hostbox).desktop("d", {"action": "takeover"})
    held = agent.refusal("browser_navigate", machine="d", url="https://example.test/")
    assert held["code"] == "control_held" and "browser_navigate" in held["next"]


def test_an_agent_chooses_a_tab_and_closing_the_last_leaves_a_blank_one(hostbox,
                                                                        agent):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    signin = {"id": "t1", "url": "https://example.test/signin", "title": "Sign in",
              "current": True}  # fmt: skip
    said = agent.tool("browser_tab", machine="d", tab="t1", action="select")
    assert said == {"tabs": [signin]}
    gone = agent.refusal("browser_tab", machine="d", tab="t7", action="select")
    assert (gone["code"], gone["retryable"]) == ("operation_conflict", False)
    assert "t7 names no open tab" in gone["message"]
    assert gone["next"].startswith("Call browser_snapshot, then call browser_tab")
    assert agent.refusal("browser_tab", machine="d", tab="t1", action="open")[
        "code"] == "bad_request"
    blank = {"id": "t2", "url": "about:blank", "title": "", "current": True}
    said = agent.tool("browser_tab", machine="d", tab="t1", action="close")
    assert said == {"tabs": [blank]}
    page = agent.tool("browser_snapshot", machine="d")
    assert (page["url"], page["snapshot"], page["tabs"]) == ("about:blank", "", [blank])
    assert agent.refusal("browser_click", machine="d", ref="e3")["code"] == (
        "operation_conflict")
    owner(hostbox).desktop("d", {"action": "takeover"})
    held = agent.refusal("browser_tab", machine="d", tab="t2", action="close")
    assert held["code"] == "control_held" and "browser_tab" in held["next"]
