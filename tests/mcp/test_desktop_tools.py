import json
import struct
import threading
import time
from base64 import b64decode

from hostbox.client.client import Client, HostboxError
from hostbox.mcp.tools import TOOLS

ON_D = {"machine": "d"}
PNG = b"\x89PNG\r\n\x1a\n"
OFF = {
    "running": False, "width": None, "height": None, "controller": "agent",
    "controllerSince": None, "yours": False, "viewers": 0, "humanRequested": None,
}  # fmt: skip


def owner(hostbox):
    return Client(hostbox.url, (hostbox.home / ".hostbox" / "token").read_text())


def refused(call):
    try:
        call()
    except HostboxError as error:
        return error.error["code"]
    raise AssertionError("not refused")


def test_an_agent_starts_a_desktop_and_stops_it(hostbox, agent):
    listed = {x["id"]: x for x in agent.tool("list_templates")["templates"]}
    assert {"desktop": True, "minMemMiB": 2048}.items() <= listed["desktop"].items()
    small = agent.refusal("create_machine", templateId="desktop", memMiB=1024)
    assert small["code"] == "bad_request" and "2048" in small["message"]
    made = agent.tool("create_machine", name="d", templateId="desktop")
    assert (made["capabilities"]["desktop"], made["spec"]["memMiB"]) == (True, 2048)
    assert agent.tool("desktop_status", machine="d") == OFF
    blind = agent.refusal("desktop_screenshot", machine="d")
    assert blind["code"] == "desktop_not_running" and "desktop_start" in blind["next"]
    on = agent.tool("desktop_start", machine="d", width=1024, height=768)
    assert (on["running"], on["width"], on["height"]) == (True, 1024, 768)
    assert (on["controller"], on["viewers"], on["yours"]) == ("agent", 0, False)
    assert on["controllerSince"]
    assert agent.tool("desktop_start", machine="d") == on
    seen = agent.ask("tools/call", name="desktop_screenshot", arguments=ON_D)
    image = seen["result"]["content"][0]
    assert (image["type"], image["mimeType"]) == ("image", "image/png")
    assert b64decode(image["data"]).startswith(PNG)
    assert struct.unpack(">II", b64decode(image["data"])[16:24]) == (1024, 768)
    assert owner(hostbox).screenshot("d").startswith(PNG)
    saved = hostbox.home / "screen.png"
    assert hostbox("desktop", "screenshot", "d", "-o", str(saved)).returncode == 0
    assert saved.read_bytes().startswith(PNG)
    shown = hostbox("desktop", "status", "d", "--json")
    assert json.loads(shown.stdout) == on, shown.stderr
    assert json.loads(hostbox("desktop", "stop", "d", "--json").stdout) == OFF
    assert agent.tool("desktop_status", machine="d") == OFF
    again = json.loads(hostbox("desktop", "start", "d", "--json").stdout)
    assert (again["running"], again["width"], again["height"]) == (True, 1280, 800)
    assert again["humanRequested"] is None
    agent.tool("stop_machine", machine="d")
    agent.tool("start_machine", machine="d")
    assert agent.tool("desktop_status", machine="d") == OFF


def test_a_machine_without_a_desktop_says_so(hostbox, agent):
    agent.tool("create_machine", name="b")
    said = agent.refusal("desktop_start", machine="b")
    assert (said["code"], said["capability"]) == ("unsupported_on_runtime", "desktop")
    agent.tool("create_machine", name="parked", templateId="desktop",
               desiredState="stopped")  # fmt: skip
    said = agent.refusal("desktop_status", machine="parked")
    assert said["code"] == "machine_not_running"


def test_an_own_token_uses_the_desktop_of_its_own_machine_alone(hostbox):
    boss = owner(hostbox)
    theirs = {"name": "theirs", "templateId": "desktop", "desiredState": "stopped"}
    boss.settle(boss.create(theirs))
    mine = Client(hostbox.url, boss.create_token({"name": "a"})["token"])
    mine.settle(mine.create({"name": "mine", "templateId": "desktop"}))
    assert mine.desktop("mine", {"action": "start"})["running"] is True
    assert refused(lambda: mine.desktop("theirs", {"action": "start"})) == "not_found"
    for action in ("takeover", "handback"):
        taken = refused(lambda action=action: mine.desktop("mine", {"action": action}))
        assert taken == "permission_denied"


def test_an_agent_asks_for_a_person_and_is_blind_while_they_hold_it(agent, hostbox):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    asked = agent.tool("desktop_request_human", machine="d", reason="a passkey")
    assert asked["humanRequested"]["reason"] == "a passkey"
    boss = owner(hostbox)
    assert boss.desktop("d", {"action": "takeover"})["yours"] is True
    blind = agent.refusal("desktop_screenshot", machine="d")
    assert blind["code"] == "control_held" and "desktop_screenshot" in blind["next"]
    assert "request_human" in blind["message"]
    assert agent.tool("desktop_status", machine="d")["controller"] == "human"
    assert boss.desktop("d", {"action": "handback"})["humanRequested"] is None
    agent.ask("tools/call", name="desktop_screenshot", arguments=ON_D)
    agent.tool("desktop_request_human", machine="d", reason="a CAPTCHA")
    assert agent.tool("desktop_clear_request", machine="d")["humanRequested"] is None
    assert agent.tool("desktop_action", machine="d", type="key", keys=["Return"]) == {
        "ok": True}
    boss.desktop("d", {"action": "takeover"})
    held = agent.refusal("desktop_action", machine="d", type="type", text="hi")
    assert held["code"] == "control_held" and "desktop_action" in held["next"]


def test_desktop_start_says_a_screenshot_is_one_colour_until_the_browser_draws():
    said = next(tool.description for tool in TOOLS if tool.name == "desktop_start")
    assert "one colour until the browser draws" in said and "huge pages" in said


def test_a_request_for_a_person_says_to_wait_for_it_to_clear(agent):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    asked = agent.tool("desktop_request_human", machine="d", reason="a passkey")
    # Before the person comes, as after they hand back: control alone tells nothing.
    assert asked["controller"] == "agent" and asked["humanRequested"]
    said = next(x.description for x in TOOLS if x.name == "desktop_request_human")
    assert "until humanRequested is null" in said and "controller is agent" not in said
    assert "desktop_status with wait_seconds" in said


def test_desktop_status_waits_in_one_call_for_the_person(agent, hostbox):
    agent.tool("create_machine", name="d", templateId="desktop")
    agent.tool("desktop_start", machine="d")
    agent.tool("desktop_request_human", machine="d", reason="a passkey")
    began, clear = time.monotonic(), {"action": "clear_request"}
    threading.Timer(0.5, owner(hostbox).desktop, ("d", clear)).start()
    said = agent.tool("desktop_status", machine="d", wait_seconds=30)
    assert said["humanRequested"] is None and 0.5 < time.monotonic() - began < 3
