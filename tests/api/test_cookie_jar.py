from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

import httpx
import pytest
from test_exec_contract import Rig, listening, served

from hostbox.api.auth import make_session
from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

SIGN_IN = 'id="signin"'


def watchable(rig) -> Rig:
    state = rig.server.app.state
    state.templates = desktop = [replace(state.templates[0], desktop=True)]

    async def templates():
        return desktop

    rig.runtime.list_templates = templates
    rig.client.desktop("t", {"action": "start"})
    made = rig.client.create_token({"name": "a", "scope": "all", "expiresInDays": 1})
    rig.agent = Client(rig.server.url, made["token"])
    return rig


@pytest.fixture
def two(fake, tmp_path):
    """Two hosts on two loopback ports, with the same owner token, so only
    what each reads tells them apart."""
    (tmp_path / "b").mkdir()
    store = Store(tmp_path / "b" / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        yield watchable(fake), watchable(Rig(server, runtime, store))
    store.close()


def at(browser: httpx.Client, rig, method: str, path: str, **kw) -> httpx.Response:
    url, origin = rig.server.url + path, {"Origin": rig.server.url}
    return browser.request(method, url, headers=origin, **kw)


def sign_in(browser: httpx.Client, rig, **body) -> str:
    """Opens the host's watch link, or its dashboard with a body, and answers
    the name of the cookie it set."""
    if not body:
        url = rig.agent.request("POST", "/v1/machines/t/desktop/view")["url"]
        body = {"code": url.partition("#")[2]}
    answer = at(browser, rig, "POST", "/v1/session", json=body)
    assert answer.status_code == 204, answer.text
    return answer.headers["set-cookie"].partition("=")[0]


def watching(browser: httpx.Client, rig) -> bool:
    page = at(browser, rig, "GET", f"/m/{rig.machine['id']}/screen").text
    asked = {"action": "status"}
    desk = f"/v1/machines/{rig.machine['id']}/desktop"
    status = at(browser, rig, "POST", desk, json=asked)
    assert (SIGN_IN not in page) is (status.status_code == 200), status.text
    return status.status_code == 200


def test_two_hosts_viewers_on_loopback_stay_signed_in_from_one_jar(two):
    a, b = two
    browser = httpx.Client()
    names = {"a": {sign_in(browser, a)}}
    sent = browser.build_request("GET", f"{b.server.url}/").headers["cookie"]
    assert names["a"] <= {x.partition("=")[0] for x in sent.split("; ")}, (
        "the jar keeps cookies by host name, not port, as a browser does")
    names["b"] = {sign_in(browser, b)}
    assert watching(browser, a) and watching(browser, b)
    names["a"].add(sign_in(browser, a, token="hbo_t"))
    assert watching(browser, a) and watching(browser, b)
    assert at(browser, a, "GET", "/v1/machines").status_code == 200
    assert not names["a"] & names["b"] and len(browser.cookies.jar) == 3
    # Each port gets every cookie in the jar, so each host must ignore the other's.
    for rig, other in ((a, "b"), (b, "a")):
        theirs = httpx.Client()
        for cookie in browser.cookies.jar:
            if cookie.name in names[other]:
                theirs.cookies.set(cookie.name, cookie.value, cookie.domain)
        assert theirs.cookies and not watching(theirs, rig)
        assert at(theirs, rig, "GET", "/v1/machines").status_code == 401
        assert SIGN_IN in at(theirs, rig, "GET", "/").text


def test_a_cookie_under_a_bare_name_signs_no_one_in(two):
    """A session under the bare name, valid at both hosts' owner token: neither
    takes it, and both pages sign in again."""
    a, b = two
    browser = httpx.Client()
    browser.cookies.set("hostbox_session", make_session("hbo_t", datetime.now(UTC)))
    for rig in (a, b):
        assert SIGN_IN in at(browser, rig, "GET", "/").text
        assert not watching(browser, rig)
        refused = at(browser, rig, "GET", "/v1/machines").json()["error"]
        assert refused["code"] == "invalid_key", refused
        assert "sign in again" in refused["message"]
