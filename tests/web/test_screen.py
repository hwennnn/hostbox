import re
from argparse import Namespace
from unittest.mock import Mock

import httpx
from test_open import followed
from test_pool_page import browser, owner, running, session, store  # noqa: F401

from hostbox.cli import connect, desktop, parser
from hostbox.client.client import Client


def test_the_screen_page_and_its_scripts_need_the_dashboard_session(owner):  # noqa: F811
    machine = running(owner, "desk")
    browser(owner)
    signed_out = owner.get("/m/desk/screen")
    assert "Sign in to" in signed_out.text and "<canvas" not in signed_out.text
    assert owner.get("/web/screen.js").status_code == 401
    assert session(owner, token="hbo_t").status_code == 204
    shown = owner.get("/m/desk/screen")
    assert '<canvas id="screen"' in shown.text and "desk" in shown.text
    assert '<script type="module" src="/web/screen.js">' in shown.text
    assert '<a href="/" target="_top">pool</a>' in shown.text
    assert 'role="status"' in shown.text
    assert 'role="img" aria-label="desk screen, view only"' in shown.text
    told = shown.headers["content-security-policy"].split("; ")
    policy = dict(part.split(" ", 1) for part in told)
    assert policy["script-src"] == "'self'" and policy["default-src"] == "'none'"
    socket = rf"'self' ws://[^ ]+/v1/machines/{machine}/vnc"
    assert re.fullmatch(socket, policy["connect-src"])
    script = owner.get("/web/screen.js")
    assert script.headers["content-type"].startswith("text/javascript")
    assert script.headers["x-content-type-options"] == "nosniff"
    assert "script-src 'self'" in script.headers["content-security-policy"]
    assert 'from "/web/rfb.js"' in script.text and "ticket" in script.text
    assert owner.get("/web/rfb.js").status_code == 200
    assert owner.get("/web/pool.js").status_code == 404


def test_desktop_open_opens_the_screen_page_with_a_code_and_no_ticket(
    monkeypatch, capsys
):
    asked, opened = [], []

    def answer(request):
        asked.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v1/admin/pair":
            return httpx.Response(200, json={"code": "7K3M-Q9XA", "expiresAt": "x"})
        return httpx.Response(200, json={"id": "m_1", "name": "desk"})

    def browse(address):
        return opened.append(followed(address)) or 1

    monkeypatch.setattr(connect.webbrowser, "open", browse)
    monkeypatch.setattr(connect, "CODE_SECONDS", 0)
    told = httpx.MockTransport(answer)
    client = Client("http://127.0.0.1:8817", "hbo_t", transport=told)
    client.tunneled = False
    desktop.open_screen(client, Namespace(machine="desk", json=False))
    assert opened == ["http://127.0.0.1:8817/m/desk/screen#7K3M-Q9XA"]
    assert capsys.readouterr().out.strip() == "Opened http://127.0.0.1:8817/m/desk/screen"
    taking = parser.build().parse_args(["desktop", "open", "desk", "--control"])
    taking.run(client, taking)
    assert opened[1] == "http://127.0.0.1:8817/m/desk/screen?control#7K3M-Q9XA"
    assert not any("/access" in call or "/desktop" in call for call in asked), asked


def test_handback_says_when_another_session_still_holds_the_controls(capsys):
    shown = {"running": True, "width": 1280, "height": 800, "controller": "human"}
    client = Mock(spec=Client)
    client.desktop.return_value = {**shown, "yours": False}
    given = parser.build().parse_args(["desktop", "handback", "desk"])
    given.run(client, given)
    client.desktop.assert_called_once_with("desk", {"action": "handback"})
    held = capsys.readouterr().out
    assert "another session: hand back in its viewer, or close it" in held
    back = desktop.said({**shown, "controller": "agent", "yours": False})
    assert back.endswith("agent holds the controls")

