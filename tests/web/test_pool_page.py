import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from socket import gethostname

import pytest
from test_lifecycle_contract import code, serving

from hostbox.api.auth import jar, make_session, session_live
from hostbox.api.pair import WRONG_CODES_ALLOWED
from hostbox.domain.idle import Signals, decide
from hostbox.domain.types import IdleAction, Lease
from hostbox.runtime.base import Stats
from hostbox.store.store import Store
from hostbox.web.page import NONE, short

OWN = {"Origin": "http://127.0.0.1:8817"}
OTHER = {"Origin": "https://evil.example"}
DENIED = (403, "permission_denied")
FETCH = re.compile(r"""(?:src|href|action)=|@import|url\(|<link\b""")


PROTOTYPE = Path(__file__).parents[2] / "docs/prototypes/pool.html"


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def owner(store):
    with serving(store) as client:
        yield client


def browser(owner, **body):
    """Drop the token, as a person's browser holds none, and sign in."""
    owner.headers.pop("Authorization")
    return session(owner, **body) if body else None


def session(owner, headers=OWN, **body):
    return owner.post("/v1/session", json=body, headers=headers)


def test_a_code_signs_in_with_a_strict_cookie_and_the_page_holds_no_token(owner, store):
    named = jar(store.meta.install_id)[0]
    agent = owner.post("/v1/admin/tokens", json={"name": "laptop"}).json()["token"]
    given = owner.post("/v1/admin/pair").json()["code"]
    signed = browser(owner, code=given)
    assert signed.status_code == 204, signed.text
    cookie = signed.headers["set-cookie"].lower()
    assert re.fullmatch(r"hostbox_session_[0-9a-f]{8}", named)
    assert cookie.startswith(f"{named}=")
    assert "httponly" in cookie and "samesite=strict" in cookie
    page = owner.get("/").text
    assert 'id="pool"' in page
    for secret in ("hbo_t", agent, owner.cookies[named], given):
        assert secret not in page
    assert code(session(owner, code=given)) == (401, "invalid_ticket")


def test_only_the_owner_token_signs_in(owner):
    agent = owner.post("/v1/admin/tokens", json={"name": "laptop"}).json()["token"]
    assert code(browser(owner, token=agent)) == (401, "invalid_key")
    assert code(session(owner, token="hbo_wrong")) == (401, "invalid_key")
    assert session(owner, token="hbo_t").status_code == 204
    assert owner.get("/v1/admin/tokens").status_code == 200


def test_wrong_codes_here_spend_the_tries_of_pairing(owner):
    given = owner.post("/v1/admin/pair").json()["code"]
    for _ in range(WRONG_CODES_ALLOWED):
        assert code(session(owner, code="0000-0000")) == (401, "invalid_ticket")
    assert code(owner.post("/v1/pair", json={"code": given})) == (401, "invalid_ticket")


def test_a_change_on_the_cookie_must_come_from_the_page_itself(owner):
    given = owner.post("/v1/admin/pair").json()["code"]
    browser(owner)
    assert code(session(owner, OTHER, code=given)) == DENIED
    assert session(owner, code=given).status_code == 204
    for headers in (OTHER, {}, {"Sec-Fetch-Site": "cross-site"}):
        assert code(owner.post("/v1/admin/reap", headers=headers)) == DENIED, headers
    assert owner.post("/v1/admin/reap", headers=OWN).status_code == 200
    assert owner.get("/v1/pool").status_code == 200
    assert code(owner.get("/v1/pool", headers=OTHER)) == DENIED
    assert code(owner.post("/mcp", headers=OWN, json={})) == DENIED


def test_a_big_session_body_is_refused_and_spends_no_try(owner):
    given = owner.post("/v1/admin/pair", headers=OWN).json()["code"]
    browser(owner)
    for _ in range(WRONG_CODES_ALLOWED):
        big = session(owner, code="x" * 2000)
        assert code(big) == (413, "too_large")
    assert session(owner, code=given).status_code == 204


def test_a_session_ends_with_its_owner_token_or_its_age(owner, store):
    now = datetime.now(UTC)
    made = make_session("hbo_a", now)
    assert session_live(made, "hbo_a", now)
    assert not session_live(made, "hbo_b", now)
    assert not session_live(made, "hbo_a", now + timedelta(days=31))
    browser(owner)
    owner.cookies.set(jar(store.meta.install_id)[0], "1.2.3")
    assert code(owner.get("/v1/pool")) == (401, "invalid_key")
    assert "hostbox pair" in owner.get("/").text


def test_the_page_asks_for_a_code_and_neither_page_leaves_the_origin(owner):
    browser(owner)
    asks = owner.get("/", headers={"Sec-Fetch-Site": "none"})
    assert asks.headers["content-type"].startswith("text/html")
    assert f"<title>hostbox · {gethostname()}</title>" in asks.text
    assert "hostbox pair" in asks.text and 'id="pool"' not in asks.text
    session(owner, token="hbo_t")
    for page in (asks.text, owner.get("/").text):
        assert not FETCH.search(page)


def rows(page, kind):
    found = re.findall(rf'<tr data-{kind}="([^"]+)"[^>]*>(.*?)</tr>', page, re.DOTALL)
    return dict(found)


def figure(page, name):
    return re.search(rf'id="f-{name}">([^<]*)<', page).group(1)


def test_the_token_table_is_what_admin_tokens_answers(owner):
    owner.post("/v1/admin/tokens", json={"name": "ci-bot"})
    sent = {"name": "eval-farm", "maxMachines": 8, "expiresInDays": None}
    owner.post("/v1/admin/tokens", json=sent)
    tokens = owner.get("/v1/admin/tokens").json()["tokens"]
    page = owner.get("/").text
    shown = rows(page, "token")
    assert set(shown) == {token["id"] for token in tokens}
    for token in tokens:
        row = shown[token["id"]]
        assert token["name"] in row and token["scope"] in row
        assert f"{token['machines']} / {token['maxMachines']}" in row
        assert "never used" in row
    assert "never" in shown[tokens[1]["id"]].replace("never used", "")
    assert figure(page, "tokens") == "2"


def test_the_machines_and_the_header_read_the_pool_and_the_host(owner):
    made = owner.post("/v1/machines", json={"name": "first"}).json()["id"]
    while owner.get(f"/v1/operations/{made}").json()["state"] != "succeeded":
        pass
    page, pool = owner.get("/").text, owner.get("/v1/pool").json()
    host = owner.get("/v1/host").json()
    (row,) = rows(page, "machine").values()
    assert "first" in row and "base" in row and "running" in row and "owner" in row
    assert f"<b class=\"on\">{pool['machines']['running']}</b> run" in page
    assert figure(page, "held") == f"{pool['slots']['held']}"
    assert figure(page, "disk") == f"{pool['disk']['usedGiB']}"
    queue = pool["queue"]
    assert figure(page, "queue") == f"{queue['interactive'] + queue['batch']}"
    assert f"/ {host['pool']['maxInstances']} held" in page
    assert host["isolation"]["statement"] in page and "fake" in page
    assert "No tokens yet" in page and "hostbox token create NAME" in page


def test_an_empty_host_says_how_to_make_a_machine(owner):
    made = owner.post("/v1/machines", json={"name": "gone", "desiredState": "stopped"})
    gone = made.json()["machineId"]
    sent = owner.delete(f"/v1/machines/{gone}", headers={"X-Confirm-Delete": gone})
    deleting = f"/v1/operations/{sent.json()['id']}"
    while owner.get(deleting).json()["state"] != "succeeded":
        pass
    page = owner.get("/").text
    assert "No machines yet" in page and "hostbox create --name first" in page


def running(owner, name, **headers):
    made = owner.post("/v1/machines", json={"name": name}, headers=headers).json()
    while owner.get(f"/v1/operations/{made['id']}").json()["state"] != "succeeded":
        pass
    return made["machineId"]


def test_each_id_is_on_one_element_so_each_tab_shows_its_own_table(owner):
    owner.post("/v1/admin/tokens", json={"name": "ci-bot"})
    running(owner, "first")
    page = owner.get("/").text
    ids = re.findall(r'\sid="([^"]*)"', page)
    assert "" not in ids and len(ids) == len(set(ids)), ids
    tabs = re.findall(r'data-tab="([^"]+)"', page)
    assert tabs == ["machines", "tokens"]
    assert all(tab in ids for tab in tabs)


def test_stops_in_is_when_the_reaper_would_end_the_run(owner, store):
    now, stop = datetime.now(UTC), IdleAction.STOP
    changed = {
        "fresh": dict(ready_at=now - timedelta(seconds=10), idle_action=stop,
                      last_activity_at=now - timedelta(minutes=10),
                      idle_after_seconds=300, max_run_minutes=-1),
        "overdue": dict(idle_action=IdleAction.NONE, max_run_minutes=1,
                        run_started_at=now - timedelta(minutes=2)),
        "leased": dict(ready_at=now - timedelta(hours=1), idle_action=stop,
                       last_activity_at=now - timedelta(hours=1),
                       idle_after_seconds=300, max_run_minutes=-1),
    }  # fmt: skip
    ids = {name: running(owner, name) for name in changed}
    lease = Lease(machine_id=ids["leased"], lease_id="l1",
                  expires_at=now + timedelta(seconds=150))  # fmt: skip
    with store.transaction() as tx:
        kept = {
            name: tx.write_machine(replace(tx.machine(ids[name]), **fields))
            for name, fields in changed.items()
        }  # fmt: skip
        tx.hold_lease(lease, now, 4)
    shown = rows(owner.get("/").text, "machine")
    assert decide(kept["overdue"], now, Signals())[1] == "max_run"
    for name, machine in kept.items():
        signals = Signals(lease_ends=lease.expires_at if name == "leased" else None)
        at = (now + timedelta(seconds=s) for s in range(3600))
        due = next(i for i, then in enumerate(at) if decide(machine, then, signals))
        cell = re.search(r'c-stops">(.*?)</td>', shown[ids[name]]).group(1)
        said = {f">in {short(due)}<", f">in {short(due - 1)}<"}
        assert any(it in cell for it in said), (name, due, cell)
    idle = {
        name: re.search(r'c-idle">(.*?)</td>', shown[id]).group(1)
        for name, id in ids.items()
    }  # fmt: skip
    assert ">10s<" in idle["fresh"] or ">11s<" in idle["fresh"], idle
    assert idle["leased"] == '<span class="muted">–</span>', idle


def test_a_machine_keeps_its_maker_after_the_token_leaves_the_list(owner, store):
    sent = owner.post("/v1/admin/tokens", json={"name": "review-agent"}).json()
    by_agent = {"Authorization": f"Bearer {sent['token']}"}
    made = running(owner, "theirs", **by_agent)
    with store.transaction() as tx:
        tx.revoke_token(sent["id"], datetime.now(UTC) - timedelta(days=8))
    page = owner.get("/").text
    assert rows(page, "token") == {}
    assert "review-agent" in rows(page, "machine")[made]


def test_a_local_host_shows_this_computer_and_its_mcp_address(owner):
    page = owner.get("/").text
    reach = page.split('<h3>Reach</h3>')[1].split("</div></div>")[0]
    assert "this computer" in reach and "http://127.0.0.1:8817/mcp" in reach


def test_each_figure_line_of_the_prototype_is_on_the_page(owner):
    drawn = PROTOTYPE.read_text().split("function cards")[1].split("function ")[0]
    labels = re.findall(r'<div class="kv"[^>]*>([^<$]+?) <b', drawn)
    assert "queue" in labels and "expiring soon" in labels
    page = owner.get("/").text
    assert [label for label in labels if f">{label} <b" not in page] == []


def test_an_origin_is_the_scheme_the_host_is_reached_by(store):
    """Loopback is plain http; a name in allowed_hosts comes through tailscale
    serve, which ends TLS, so its page is https."""
    with serving(store, allowed_hosts=("box.tail.ts.net",)) as owner:
        browser(owner, token="hbo_t")
        named = {"Host": "box.tail.ts.net"}
        for n, (host, wrong, right) in enumerate((
            ({}, "https://127.0.0.1:8817", "http://127.0.0.1:8817"),
            ({"Host": "localhost:8817"}, "https://localhost:8817",
             "http://localhost:8817"),
            (named, "http://box.tail.ts.net", "https://box.tail.ts.net"),
        )):  # fmt: skip
            sent, bad, good = {"name": f"t{n}"}, {"Origin": wrong}, {"Origin": right}
            tried = owner.post("/v1/admin/tokens", json=sent, headers=host | bad)
            assert tried.status_code == 403, (wrong, tried.text)
            assert code(owner.get("/v1/pool", headers=host | bad)) == DENIED
            made = owner.post("/v1/admin/tokens", json=sent, headers=host | good)
            assert made.status_code == 201, (right, made.text)
        given = owner.post("/v1/admin/pair", headers=OWN).json()["code"]
        signed = session(owner, {"Origin": "http://box.tail.ts.net"} | named,
                         code=given)  # fmt: skip
        assert code(signed) == DENIED
        given = owner.post("/v1/admin/pair", headers=OWN).json()["code"]
        local = session(owner, code=given).headers["set-cookie"].lower()
        assert "secure" not in local
        given = owner.post("/v1/admin/pair", headers=OWN).json()["code"]
        signed = session(owner, {"Origin": "https://box.tail.ts.net"} | named,
                         code=given)  # fmt: skip
        assert "secure" in signed.headers["set-cookie"].lower()


def cpu_shown(owner, id):
    return re.search(r'c-cpu">(.*?)</td>', rows(owner.get("/").text, "machine")[id])[1]


def test_cpu_is_a_rate_within_one_run_and_a_reset_shows_a_dash(owner, monkeypatch):
    id, sampler = running(owner, "box"), owner.app.state.sampler
    clock, spent = [datetime.now(UTC) - timedelta(minutes=5)], [0.0]
    sampler._now = lambda: clock[0]

    async def stats(instance_id):
        return Stats(cpu_seconds=spent[0], mem_bytes=2**20, mem_limit_bytes=2**30,
                     pids=1, disk_used_bytes=0)  # fmt: skip

    monkeypatch.setattr(sampler._runtime, "stats", stats)

    def tick(cpu):
        clock[0], spent[0] = clock[0] + timedelta(seconds=30), cpu
        owner.portal.call(sampler.tick)

    tick(0)
    tick(30)
    assert cpu_shown(owner, id) == "100%"
    for verb in ("stop", "start"):
        made = owner.post(f"/v1/machines/{id}/{verb}", json={}).json()
        while owner.get(f"/v1/operations/{made['id']}").json()["state"] != "succeeded":
            pass
    mem = re.search(r'c-mem">(.*?)</td>', rows(owner.get("/").text, "machine")[id])
    assert mem[1].startswith(NONE), mem[1]
    tick(0)
    assert cpu_shown(owner, id) == NONE
    assert figure(owner.get("/").text, "cpu") == "0.0"
    tick(15)
    assert cpu_shown(owner, id) == "50%"
    tick(3)
    assert cpu_shown(owner, id) == NONE
    tick(18)
    assert cpu_shown(owner, id) == "50%"


def test_slots_and_the_disk_pool_draw_the_prototypes_meters(owner, monkeypatch):
    id, sampler = running(owner, "box"), owner.app.state.sampler

    async def stats(instance_id):
        return Stats(cpu_seconds=0, mem_bytes=480 * 2**20, mem_limit_bytes=2**29,
                     pids=1, disk_used_bytes=0)  # fmt: skip

    monkeypatch.setattr(sampler._runtime, "stats", stats)
    monkeypatch.setattr(type(owner.app.state.reconciler), "disk_use_bytes", 5 * 2**30)
    owner.portal.call(sampler.tick)
    page = owner.get("/").text
    slots = page.split('<div class="slots">')[1].split("<h3>")[0]
    spec = owner.get(f"/v1/machines/{id}").json()["spec"]["memMiB"]
    width = f"{480 / spec * 100:.0f}%"
    assert f'class="meter"><i class="{"hot" if 480 / spec > 0.9 else ""}" ' \
        f'style="width:{width}"></i></div>' in slots, slots
    assert slots.count('<div class="meter"></div>') == 3
    disk = page.split("<h3>Disk pool</h3>")[1]
    assert 'class="meter disk"><i style="width:25%"></i></div>' in disk
    assert "<span>25% used</span><span>15.0 GiB free</span>" in disk


def test_on_a_phone_the_counts_keep_a_dot_between_run_and_err(owner):
    page = owner.get("/").text
    pills = page.split('<div class="pills" data-live>')[1].split("</div>")[0]
    shown = re.sub(r'<(\w+) class="s-hide">.*?</\1>', "", pills)
    assert re.sub(r"<[^>]+>", "", shown) == "0 run·0 err", shown


def test_a_machine_that_asks_for_a_person_comes_first_and_links_its_screen(owner):
    alpha = running(owner, "alpha")
    made = owner.post("/v1/machines", json={"name": "zed", "templateId": "big"}).json()
    while owner.get(f"/v1/operations/{made['id']}").json()["state"] != "succeeded":
        pass
    zed, desk = made["machineId"], f"/v1/machines/{made['machineId']}/desktop"
    owner.post(desk, json={"action": "start"})
    reason = "<b>a passkey</b> " + "x" * 239
    asked = owner.post(desk, json={"action": "request_human", "reason": reason})
    assert asked.json()["humanRequested"]["reason"] == reason
    page = owner.get("/").text
    first = list(rows(page, "machine").values())[0]
    assert first.startswith(f'<td class="name"><a href="/m/{zed}">zed')
    line = re.search(r'<tr class="errline asking"[^>]*>(.*?)</tr>', page).group(1)
    assert "Asks for a person" in line and f'<a href="/m/{zed}">open zed</a>' in line
    assert "&lt;b&gt;a passkey&lt;/b&gt; " + "x" * 239 in line and "<b>a" not in line
    assert re.search(r">\d+s</span> ago", line)
    needs = page.split('id="needs"')[1].split("</aside>")[0]
    assert "zed asks for a person" in needs and "hostbox desktop open zed" in needs
    assert "<b>a passkey" not in needs
    owner.post(desk, json={"action": "clear_request"})
    page = owner.get("/").text
    assert "Asks for a person" not in page and "asks for a person" not in page
    first = list(rows(page, "machine").values())[0]
    assert first.startswith(f'<td class="name"><a href="/m/{alpha}">alpha')
