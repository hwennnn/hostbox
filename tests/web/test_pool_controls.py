import json
import re
from html.parser import HTMLParser
from uuid import uuid4

import pytest
from test_lifecycle_contract import code, serving
from test_pool_page import DENIED, OTHER, OWN, browser, running

from hostbox.store.store import Store
from hostbox.web import page as pages
from hostbox.web.page import SCRIPT


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def owner(store):
    with serving(store) as client:
        client.event_hooks["request"] = []
        yield client


class Buttons(HTMLParser):
    def __init__(self, page):
        super().__init__()
        self.found, self.rows, self.row = [], [], None
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "tr":
            self.row = attrs
            self.rows.append(attrs)
        if tag == "button" and "data-do" in attrs:
            self.found.append(attrs | {"row": self.row})


def buttons(owner):
    return Buttons(owner.get("/").text).found


def button(owner, label):
    (found,) = [b for b in buttons(owner) if b["data-yes"] == label]
    return found


def press(owner, found, headers=OWN, **body):
    """The request pool.js sends for a button and the choice its confirmation took."""
    method, path = found["data-do"].split(" ")
    sent = body or json.loads(found.get("data-body") or "null")
    key = {"Idempotency-Key": uuid4().hex}
    if sent is None:
        return owner.request(method, path, headers=headers | key)
    return owner.request(method, path, json=sent, headers=headers | key)


def signed_in(owner):
    given = owner.post("/v1/admin/pair", headers={"Idempotency-Key": "p"}).json()
    browser(owner, code=given["code"])


def state_of(owner, machine):
    owner.headers["Authorization"] = "Bearer hbo_t"
    try:
        return owner.get(f"/v1/machines/{machine}").json()["state"]
    finally:
        owner.headers.pop("Authorization")


def test_stop_asks_naming_the_machine_and_sends_its_stop(owner):
    first = running(owner, "first", **{"Idempotency-Key": "a"})
    signed_in(owner)
    (stop,) = [b for b in buttons(owner) if b["data-do"].endswith("/stop")]
    assert stop["data-do"] == f"POST /v1/machines/{first}/stop"
    assert "first" in stop["data-ask"] and stop["data-yes"] == "Stop first"
    assert stop["row"]["data-machine"] == first
    assert code(press(owner, stop, OTHER)) == DENIED
    assert state_of(owner, first) == "running"
    assert press(owner, stop).status_code == 202
    while state_of(owner, first) != "stopped":
        pass
    assert not [b for b in buttons(owner) if b["data-do"].endswith("/stop")]


def test_revoke_names_the_token_and_the_machines_a_stop_would_end(owner):
    made = owner.post(
        "/v1/admin/tokens", json={"name": "ci-bot", "scope": "own"},
        headers={"Idempotency-Key": "t"},
    ).json()  # fmt: skip
    agent = {"Authorization": f"Bearer {made['token']}", "Idempotency-Key": "b"}
    first = running(owner, "first", **agent)
    signed_in(owner)
    revoke = button(owner, "Revoke ci-bot")
    assert revoke["data-do"] == f"DELETE /v1/admin/tokens/{made['id']}"
    assert "ci-bot" in revoke["data-ask"]
    assert revoke["data-stops"] == "Revoke and stop first"
    assert code(press(owner, revoke, OTHER, stopMachines=True)) == DENIED
    assert state_of(owner, first) == "running"
    answer = press(owner, revoke, stopMachines=True)
    assert answer.status_code == 200 and answer.json()["revokedAt"]
    while state_of(owner, first) != "stopped":
        pass
    assert not [b for b in buttons(owner) if b["data-yes"] == "Revoke ci-bot"]


def test_a_token_with_nothing_running_offers_no_stop(owner):
    owner.post("/v1/admin/tokens", json={"name": "idle"}, headers={"I": "1"})
    signed_in(owner)
    assert "data-stops" not in button(owner, "Revoke idle")


def test_reap_now_asks_nothing_and_answers_the_report(owner):
    signed_in(owner)
    reap = button(owner, "Reap now")
    assert reap["data-do"] == "POST /v1/admin/reap" and "data-ask" not in reap
    assert code(press(owner, reap, OTHER)) == DENIED
    assert set(press(owner, reap).json()) == {"reaper", "reconciler"}


def test_drain_asks_once_and_the_banner_resumes(owner):
    running(owner, "first", **{"Idempotency-Key": "c"})
    signed_in(owner)
    drain = button(owner, "Drain")
    assert drain["data-do"] == "POST /v1/admin/drain" and "data-body" not in drain
    assert "1 running machine" in drain["data-ask"]
    assert code(press(owner, drain, OTHER)) == DENIED
    assert press(owner, drain).json()["draining"] is True
    assert not [b for b in buttons(owner) if b["data-yes"] == "Drain"]
    resume = button(owner, "Resume")
    assert "data-ask" not in resume
    assert json.loads(resume["data-body"]) == {"resume": True}
    assert code(press(owner, resume, OTHER)) == DENIED
    assert press(owner, resume).json()["draining"] is False


def test_reap_and_drain_say_what_they_do(owner):
    page = owner.get("/").text
    told = {"Reap now": "Stop what is idle", "Drain": "Before an upgrade"}
    for label, said in told.items():
        assert re.search(rf'title="{said}[^"]*">{label}</button>', page), label


def test_the_tab_counts_the_tokens_that_still_work_as_the_figure_does(owner):
    made = [owner.post("/v1/admin/tokens", json={"name": n}).json() for n in ("a", "b")]
    owner.request("DELETE", f"/v1/admin/tokens/{made[0]['id']}", json={})
    page = owner.get("/").text
    assert re.search(r"Tokens <span[^>]*>1</span>", page)
    assert re.search(r'id="f-tokens">1<', page)


@pytest.mark.parametrize(
    ("uid", "said"), [(0, "sudo hostbox pair"), (501, "hostbox pair")]
)
def test_the_sign_in_page_gives_the_command_that_works_there(monkeypatch, uid, said):
    monkeypatch.setattr(pages.os, "geteuid", lambda: uid)
    assert f"Run <code>{said}</code> on the host" in pages.signin("devbox")


def test_the_script_sends_what_a_button_declares_and_never_confirms_by_dialog():
    for said in ("dataset.do", "dataset.body", "Idempotency-Key", "application/json"):
        assert said in SCRIPT
    assert "confirm(" not in SCRIPT and "alert(" not in SCRIPT


def test_every_row_says_what_the_filter_finds_it_by(owner):
    made = owner.post(
        "/v1/admin/tokens", json={"name": "ci-bot", "scope": "own"},
        headers={"Idempotency-Key": "t"},
    ).json()  # fmt: skip
    agent = {"Authorization": f"Bearer {made['token']}", "Idempotency-Key": "d"}
    running(owner, "first", **agent)
    signed_in(owner)
    page = owner.get("/").text
    rows = [r for r in Buttons(page).rows if "data-find" in r]
    machine, token = rows
    assert machine["data-find"] == "first base running ci-bot"
    assert token["data-find"] == "ci-bot own"
    assert 'id="filter"' in page and "Filter by name, state, token" in page
