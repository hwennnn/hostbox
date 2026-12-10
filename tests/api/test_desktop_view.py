import asyncio
import json
import struct
from dataclasses import replace

import httpx
import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

from hostbox.api import auth
from hostbox.api.mcp import serve
from hostbox.client.client import Client, HostboxError
from hostbox.mcp.server import remote

UPDATE = struct.pack(">BBHHHH", 3, 0, 0, 0, 1280, 800)
SIGN_IN = 'id="signin"'


@pytest.fixture
def screen(fake):
    state = fake.server.app.state
    state.templates = desktop = [replace(state.templates[0], desktop=True)]

    async def templates():
        return desktop

    fake.runtime.list_templates = templates
    fake.client.desktop("t", {"action": "start"})
    made = fake.client.create_token({"name": "a", "scope": "all", "expiresInDays": 1})
    fake.agent, fake.agent_id = Client(fake.server.url, made["token"]), made["id"]
    fake.desk = f"/v1/machines/{fake.machine['id']}/desktop"
    return fake


def person(rig) -> httpx.Client:
    """A browser: no token, and its own origin on every request."""
    return httpx.Client(base_url=rig.server.url, headers={"Origin": rig.server.url})


def opened(rig, link: dict) -> httpx.Client:
    page, _, code = link["url"].partition("#")
    browser = person(rig)
    assert browser.post("/v1/session", json={"code": code}).status_code == 204
    assert SIGN_IN not in browser.get(page.removeprefix(rig.server.url)).text
    return browser


def view(client) -> dict:
    return client.request("POST", "/v1/machines/t/desktop/view")


def said(answer: httpx.Response) -> tuple[int, str]:
    return answer.status_code, answer.json()["error"]["code"]


def test_an_agent_mints_a_one_use_link_to_this_machine_screen(screen):
    link = view(screen.agent)
    assert set(link) == {"url", "expiresAt"}
    page, _, code = link["url"].partition("#")
    assert page == f"{screen.server.url}/m/{screen.machine['id']}/screen"
    assert len(code) >= 32
    assert SIGN_IN in person(screen).get(page.removeprefix(screen.server.url)).text
    opened(screen, link)
    assert said(person(screen).post("/v1/session", json={"code": code})) == (
        401, "invalid_ticket")
    made = screen.client.create_token({"name": "o", "scope": "own"})
    with pytest.raises(HostboxError) as no:
        view(Client(screen.server.url, made["token"]))
    assert no.value.code == "not_found"


def test_the_link_opens_that_screen_and_nothing_else(screen):
    browser, desk = opened(screen, view(screen.agent)), screen.desk
    other = screen.client.settle(screen.client.create({"name": "u"}), 60)
    assert SIGN_IN in browser.get("/").text
    assert SIGN_IN in browser.get(f"/m/{other['id']}/screen").text
    mine = f"/v1/machines/{screen.machine['id']}"
    for method, path, body in (
        ("GET", "/v1/machines", None), ("GET", f"/v1/machines/{other['id']}", None),
        ("GET", "/v1/host", None), ("POST", f"{mine}/exec", {"argv": ["true"]}),
        ("POST", f"{mine}/access", {"purpose": "port", "port": 8000}),
        ("POST", desk, {"action": "stop"}), ("POST", f"{mine}/desktop/view", None),
        ("POST", desk, {"action": "request_human", "reason": "a passkey"}),
    ):  # fmt: skip
        answer = browser.request(method, path, json=body)
        assert said(answer) == (403, "permission_denied"), (method, path)
    assert browser.get(mine).json()["id"] == screen.machine["id"]
    status = browser.post(desk, json={"action": "status"}).json()
    assert (status["running"], status["controller"], status["yours"]) == (
        True, "agent", False)
    asked = browser.post(f"{mine}/access", json={"purpose": "vnc"})
    assert asked.status_code == 200 and asked.json()["ticket"]


def test_the_link_shows_nothing_while_another_person_holds_control(screen):
    browser, desk = opened(screen, view(screen.agent)), screen.desk
    mine = f"/v1/machines/{screen.machine['id']}"
    screen.client.desktop("t", {"action": "takeover"})
    assert said(browser.post(f"{mine}/access", json={"purpose": "vnc"})) == (
        409, "control_held")
    taking = browser.post(desk, json={"action": "takeover"})
    assert said(taking) == (409, "control_held")
    screen.client.desktop("t", {"action": "handback"})
    taken = browser.post(desk, json={"action": "takeover"}).json()
    assert (taken["controller"], taken["yours"]) == ("human", True)
    assert browser.post(f"{mine}/access", json={"purpose": "vnc"}).status_code == 200
    screen.client.desktop("t", {"action": "takeover"})
    assert browser.post(desk, json={"action": "status"}).json()["yours"] is False


def test_a_link_viewer_is_cut_when_another_person_takes_control(screen):
    browser = opened(screen, view(screen.agent))
    mine = f"/v1/machines/{screen.machine['id']}"
    given = browser.post(f"{mine}/access", json={"purpose": "vnc"}).json()

    async def watched() -> bytes:
        address, dial = screen.client.socket(given["url"])
        offered = ["hostbox-vnc.v1", f"hostbox-ticket.{given['ticket']}"]
        seen = b""
        async with connect(address, subprotocols=offered, proxy=None, **dial) as ws:
            assert await ws.recv() == b"RFB 003.008\n"
            await asyncio.to_thread(screen.client.desktop, "t", {"action": "takeover"})
            await ws.send(b"RFB 003.008\n\x01\x00" + UPDATE)
            async with asyncio.timeout(10):
                async for message in ws:
                    seen += message
        return seen

    assert asyncio.run(watched()) == b""


def test_a_link_ends_with_the_token_that_made_it(screen):
    browser = opened(screen, view(screen.agent))
    screen.client.request("DELETE", f"/v1/admin/tokens/{screen.agent_id}")
    assert said(browser.post(screen.desk, json={"action": "status"})) == (
        401, "invalid_key")
    assert SIGN_IN in browser.get(f"/m/{screen.machine['id']}/screen").text


def test_the_tool_names_the_address_the_agent_reached_hostbox_at(screen):
    app, name = screen.server.app, "devbox.tail1234.ts.net"
    app.state.names, app.state.mcp = (*app.state.names, name), remote
    app.add_api_route("/mcp", serve, methods=["POST"])
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "desktop_view", "arguments": {"machine": "t"}}}
    sent = {"Authorization": f"Bearer {screen.agent.token}", "Host": name}
    answer = httpx.post(f"{screen.server.url}/mcp", json=body, headers=sent).json()
    shown = json.loads(answer["result"]["content"][0]["text"])
    assert shown["url"].startswith(f"https://{name}/m/{screen.machine['id']}/screen#")


@pytest.mark.parametrize("ends", ["token", "hours", "rotation"])
def test_a_link_viewer_and_its_tickets_end_with_the_link(
    screen, monkeypatch, tmp_path, ends
):
    monkeypatch.setattr(auth, "LINK_SECONDS", 2 if ends == "hours" else 3600)
    browser, gone = opened(screen, view(screen.agent)), screen.agent_id
    access = f"/v1/machines/{screen.machine['id']}/access"
    kept, seen = (browser.post(access, json={"purpose": "vnc"}).json() for _ in "ab")

    def dial(given):
        address, sent = screen.client.socket(given["url"])
        offered = ["hostbox-vnc.v1", f"hostbox-ticket.{given['ticket']}"]
        return connect(address, subprotocols=offered, proxy=None, **sent)

    async def watched():
        async with dial(seen) as ws:
            assert await ws.recv() == b"RFB 003.008\n"
            if ends == "token":
                await asyncio.to_thread(screen.client.request, "DELETE",
                                        f"/v1/admin/tokens/{gone}")  # fmt: skip
            if ends == "rotation":
                (path := tmp_path / "token").write_text(f"hbo_{'n' * 43}")
                state = screen.server.app.state
                monkeypatch.setattr(state, "token_file", path)
                monkeypatch.setattr(state, "token_seen", None)
            async with asyncio.timeout(5):
                await ws.wait_closed()
        with pytest.raises(InvalidStatus) as no:
            async with dial(kept):
                pass
        return no.value.response.status_code

    assert asyncio.run(watched()) == 401


def test_rotate_owner_ends_unused_link_codes_and_link_sessions(screen, tmp_path):
    state, path = screen.server.app.state, tmp_path / "token"
    unused, browser = view(screen.agent), opened(screen, view(screen.agent))
    path.write_text(new := f"hbo_{'n' * 43}")
    state.token_file, state.token_seen = path, None
    assert Client(screen.server.url, new).request("GET", "/v1/machines/t")
    code = unused["url"].partition("#")[2]
    assert said(person(screen).post("/v1/session", json={"code": code})) == (
        401, "invalid_ticket")
    assert said(browser.post(screen.desk, json={"action": "status"})) == (
        401, "invalid_key")


FOLLOWED = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document", "Sec-Fetch-User": "?1"}  # fmt: skip


def test_a_link_followed_from_a_chat_on_another_site_opens_the_sign_in(screen):
    page, _, code = view(screen.agent)["url"].partition("#")
    fresh = httpx.Client(base_url=screen.server.url)
    for followed in (page, "/"):
        assert SIGN_IN in fresh.get(followed, headers=FOLLOWED).text
    for method, path in (("GET", "/v1/machines"),
                         ("POST", "/v1/session"), ("GET", "/web/screen.js")):
        answer = fresh.request(method, path, headers=FOLLOWED, json={"code": code})
        assert said(answer) == (403, "permission_denied"), path
    fetched = {**FOLLOWED, "Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"}
    assert said(fresh.get(page, headers=fetched)) == (403, "permission_denied")
    with_origin = {**FOLLOWED, "Origin": "https://chat.example"}
    assert said(fresh.get(page, headers=with_origin)) == (403, "permission_denied")
    origin = {"Origin": screen.server.url, "Sec-Fetch-Site": "same-origin"}
    signed = fresh.post("/v1/session", json={"code": code}, headers=origin)
    assert signed.status_code == 204
    assert "samesite=strict" in signed.headers["set-cookie"].lower()
    shown = fresh.get(page, headers=FOLLOWED).text
    assert SIGN_IN in shown, "a cross-site navigation carries no session"
    own = {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Mode": "navigate"}
    assert SIGN_IN not in fresh.get(page, headers=own).text
