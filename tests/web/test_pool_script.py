"""pool.js in a real headless Chrome, driven over the DevTools protocol.

Skipped without Chrome. HOSTBOX_CHROME names the binary where it is not in
the usual place: HOSTBOX_CHROME=/path/to/chrome uv run pytest tests/web."""

import argparse
import json
import os
import shutil
import subprocess
from functools import partial
from pathlib import Path
from time import monotonic, sleep

import httpx
import pytest
from test_exec_contract import listening
from test_lifecycle_contract import TEMPLATES
from test_pool_page import running
from websockets.sync.client import connect

from hostbox.api import wire
from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli import connect as cli
from hostbox.cli import desktop
from hostbox.client.client import Client
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

MAC = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
FOUND = (os.environ.get("HOSTBOX_CHROME"), MAC, shutil.which("google-chrome"))
CHROME = next((path for path in FOUND if path and Path(path).exists()), None)
# The viewer imports these marks too. Share one worker across both browser modules.
pytestmark = [
    pytest.mark.skipif(not CHROME, reason="needs Chrome or HOSTBOX_CHROME"),
    pytest.mark.xdist_group("chrome"),
]
ASKED = "document.getElementById('asked').textContent"
UNKNOWN = "may or may not"
AUTH = {"Authorization": "Bearer hbo_t"}
SOON = "t => ms => t.call(AbortSignal, ms / 1000)"


def until(check, what, *, timeout=10):
    deadline = monotonic() + timeout
    while not check():
        assert monotonic() < deadline, what
        sleep(0.05)


class Tab:
    def __init__(self, ws):
        self.ws, self.sent, self.events = ws, 0, []

    def __call__(self, method, **params):
        self.sent += 1
        self.ws.send(json.dumps({"id": self.sent, "method": method, "params": params}))
        while (said := json.loads(self.ws.recv(10))).get("id") != self.sent:
            self.events.append(said)
        return said.get("result", {})

    def js(self, expression):
        found = self("Runtime.evaluate", expression=expression, returnByValue=True)
        return found.get("result", {}).get("value")

    def until(self, expression):
        until(lambda: self.js(expression), expression)

    def click(self, selector):
        found = f"document.querySelector({json.dumps(selector)})"
        self.js(f"{found}.scrollIntoView({{block: 'center'}})")
        box = f"{found}.getBoundingClientRect()"
        x, y = self.js(f"(b => [b.x + b.width / 2, b.y + b.height / 2])({box})")
        for kind in ("mousePressed", "mouseReleased"):
            at = {"x": x, "y": y, "button": "left", "clickCount": 1}
            self("Input.dispatchMouseEvent", type=kind, **at)

    def paused(self):
        paused = "Fetch.requestPaused"
        while not (found := [e for e in self.events if e.get("method") == paused]):
            self.events.append(json.loads(self.ws.recv(10)))
        self.events.remove(found[0])
        return found[0]["params"]


@pytest.fixture(scope="module")
def chrome(tmp_path_factory):
    profile = tmp_path_factory.mktemp("chrome")
    flags = ["--headless=new", "--remote-debugging-port=0", "--no-first-run",
             "--use-mock-keychain"]  # fmt: skip
    process = subprocess.Popen(
        [CHROME, *flags, f"--user-data-dir={profile}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    try:
        told = profile / "DevToolsActivePort"
        until(
            lambda: process.poll() is not None
            or (told.exists() and told.read_text().strip()),
            "Chrome's DevTools port",
            timeout=30,
        )
        if (status := process.poll()) is not None:
            pytest.fail(f"Chrome exited with status {status} before opening DevTools")
        yield f"http://127.0.0.1:{told.read_text().split()[0]}"
    finally:
        process.terminate()
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(10)


@pytest.fixture
def page(tmp_path, chrome):
    """A tab, hostboxd on a port of its own, and the owner's client."""
    store = Store(tmp_path / "db")
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=TEMPLATES)
    budget = Budget(max_instances=4, mem_budget_mib=2048, vcpu_budget=4)
    host = Host(budget=budget)
    made = httpx.put(f"{chrome}/json/new?about:blank").json()
    devtools = connect(made["webSocketDebuggerUrl"], max_size=None)
    app = partial(create_app, store, runtime, host, "hbo_t")
    with listening(app) as server, devtools as ws:
        owner = httpx.Client(base_url=server.url, headers=AUTH)
        tab = Tab(ws)
        tab("Network.clearBrowserCookies")
        tab.owner, tab.url, tab.runtime = owner, server.url, runtime
        tab.app = server.app
        yield tab
    httpx.get(f"{chrome}/json/close/{made['id']}")
    store.close()


def signed_in(tab):
    given = tab.owner.post("/v1/admin/pair", headers={"Idempotency-Key": "p"})
    code = given.json()["code"]
    tab("Page.navigate", url=f"{tab.url}/#{code}")
    tab.until("!!document.getElementById('pool')")


def reaches(tab, machine, state):
    path = f"/v1/machines/{machine}"
    until(lambda: tab.owner.get(path).json()["state"] == state, state)


def test_stop_asks_cancel_closes_the_bar_and_yes_stops(page):
    first = running(page.owner, "first", **{"Idempotency-Key": "a"})
    signed_in(page)
    stop = f"tr[data-machine='{first}'] [data-do]"
    page.click(stop)
    assert page.js(ASKED).startswith("Stop first?")
    assert page.js("document.querySelector('tr.sel').dataset.machine") == first
    page.click("#no")
    assert page.js("document.getElementById('ask').hidden")
    assert not page.js("document.querySelector('tr.sel')")
    page.click(stop)
    page.click("#yes")
    reaches(page, first, "stopped")


NAMES = "[...document.querySelectorAll('tr[data-machine]')].map(r => r.dataset.machine)"


def test_a_row_keeps_its_place_while_the_pointer_is_on_the_list(page):
    """A stopped machine went below the running ones, so its neighbour's Stop came
    up under a click meant for it."""
    made = [running(page.owner, n, **{"Idempotency-Key": n}) for n in ("a", "b", "c")]
    signed_in(page)
    first = "document.querySelector('td.name')"
    page.js(f"{first}.scrollIntoView({{block: 'center'}})")
    x, y = page.js(f"(b => [b.x + 20, b.y + 9])({first}.getBoundingClientRect())")
    page("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    page.owner.post(f"/v1/machines/{made[0]}/stop", headers={"Idempotency-Key": "s"})
    page.until("document.querySelector('td.c-st').textContent == 'stopped'")
    assert page.js(NAMES) == made
    page("Input.dispatchMouseEvent", type="mouseMoved", x=5, y=5)
    page.until(f"{NAMES}[0] != {json.dumps(made[0])}")
    assert page.js(NAMES) == [made[1], made[2], made[0]]


def test_the_ask_bar_closes_with_the_tab_it_asks_about(page):
    first = running(page.owner, "first", **{"Idempotency-Key": "a"})
    signed_in(page)
    page.click(f"tr[data-machine='{first}'] [data-do]")
    assert not page.js("document.getElementById('ask').hidden")
    page.click("[data-tab=tokens]")
    assert page.js("document.getElementById('ask').hidden")


@pytest.mark.parametrize("wide", [1190, 1230, 1440])
def test_every_stop_is_inside_the_list_beside_what_needs_you(page, wide):
    size = {"height": 700, "deviceScaleFactor": 1, "mobile": False}
    page("Emulation.setDeviceMetricsOverride", width=wide, **size)
    body = {"name": "laptop-claude-code"}
    token = page.owner.post("/v1/admin/tokens", json=body).json()["token"]
    agent = {"Authorization": f"Bearer {token}"}
    mine = httpx.Client(base_url=page.url, headers=agent)
    made = running(mine, "build-worker", **{"Idempotency-Key": "a"})
    long = {"cmd": "echo a command that is longer than its column"}
    mine.post(f"/v1/machines/{made}/exec", json=long)
    signed_in(page)
    right = "document.querySelector('{}').getBoundingClientRect().right"
    stop, box = (page.js(right.format(x)) for x in ("tr [data-do]", "#machines"))
    assert stop <= box, (stop, box)


def test_the_filter_shows_only_rows_with_every_word(page):
    for name in ("alpha", "beta"):
        running(page.owner, name, **{"Idempotency-Key": name})
    signed_in(page)
    page.click("#filter")
    page("Input.insertText", text="BETA run")
    shown = "[...document.querySelectorAll('tr[data-find]')].filter(r => !r.hidden)"
    assert page.js(f"{shown}.map(r => r.dataset.find)") == ["beta base running owner"]


def test_a_refused_connection_says_the_outcome_is_unknown_and_retries_its_key(page):
    first = running(page.owner, "first", **{"Idempotency-Key": "a"})
    signed_in(page)
    page("Fetch.enable", patterns=[{"urlPattern": "*/stop"}])
    page.click(f"tr[data-machine='{first}'] [data-do]")
    page.click("#yes")
    held = page.paused()
    refused = {"requestId": held["requestId"], "errorReason": "ConnectionRefused"}
    page("Fetch.failRequest", **refused)
    page.until(f"{ASKED}.includes('{UNKNOWN}')")
    shown = "['yes', 'no', 'also'].map(id => document.getElementById(id))"
    state = f"{shown}.map(b => [b.textContent, b.hidden, b.disabled])"
    assert page.js(state)[:2] == [["Try again", False, False], ["Cancel", False, False]]
    assert page.js(state)[2][1] is True
    assert page.owner.get(f"/v1/machines/{first}").json()["state"] == "running"
    page.click("#yes")
    again = page.paused()
    key = "Idempotency-Key"
    assert again["request"]["headers"][key] == held["request"]["headers"][key]
    page("Fetch.continueRequest", requestId=again["requestId"])
    reaches(page, first, "stopped")


def test_a_request_with_no_answer_in_time_says_so_and_cancel_closes(page):
    signed_in(page)
    page.js(f"AbortSignal.timeout = ({SOON})(AbortSignal.timeout)")
    page("Fetch.enable", patterns=[{"urlPattern": "*/reap"}])
    page.click("[data-yes='Reap now']")
    page.paused()
    page.until(f"{ASKED}.includes('{UNKNOWN}')")
    assert page.js("document.getElementById('yes').hidden"), "reap is not offered twice"
    page.click("#no")
    assert page.js("document.getElementById('ask').hidden")


def test_a_sign_in_with_no_answer_says_so_and_asks_for_a_new_code(page):
    page("Fetch.enable", patterns=[{"urlPattern": "*/v1/session"}])
    page("Page.navigate", url=f"{page.url}/#a-code")
    held = page.paused()
    page("Fetch.failRequest", requestId=held["requestId"], errorReason="TimedOut")
    page.until("document.getElementById('said').textContent.includes('did not answer')")


FRESH = "document.getElementById('fresh').textContent"


def test_copy_puts_the_command_on_the_clipboard_with_no_dialog(page):
    page.owner.post("/v1/admin/drain", json={}, headers={"Idempotency-Key": "d"})
    signed_in(page)
    granted = ["clipboardReadWrite", "clipboardSanitizedWrite"]
    page("Browser.grantPermissions", origin=page.url, permissions=granted)
    page.click("[data-copy='hostbox admin drain --resume']")
    page.until("document.querySelector('[data-copy]').textContent === 'Copied'")
    read = page("Runtime.evaluate", expression="navigator.clipboard.readText()",
                awaitPromise=True, userGesture=True)  # fmt: skip
    assert read["result"]["value"] == "hostbox admin drain --resume"


def test_a_row_is_replaced_live_and_the_filter_and_ask_bar_stay(page):
    ids = {n: running(page.owner, n, **{"Idempotency-Key": n}) for n in ("a", "beta")}
    signed_in(page)
    page.click(f"tr[data-machine='{ids['beta']}'] [data-do]")
    page.click("#filter")
    page("Input.insertText", text="beta")
    row = f"document.querySelector(\"tr[data-machine='{ids['beta']}']\")"
    page.js(f"window.old = {row}")
    sent = {"Idempotency-Key": "s"}
    page.owner.post(f"/v1/machines/{ids['beta']}/stop", json={}, headers=sent)
    page.until(f"{row}.textContent.includes('stopped') && {row} !== window.old")
    alpha = f"document.querySelector(\"tr[data-machine='{ids['a']}']\")"
    assert page.js(f"{alpha}.hidden && !{row}.hidden")
    assert page.js("document.getElementById('filter').value") == "beta"
    assert page.js(ASKED).startswith("Stop beta?")
    assert page.js("!document.getElementById('ask').hidden")


def test_the_stream_reconnects_and_the_header_says_when_it_is_down(page):
    page("Fetch.enable", patterns=[{"urlPattern": "*/v1/events/stream*"}])
    signed_in(page)
    first = page.paused()
    page("Fetch.failRequest", requestId=first["requestId"], errorReason="Failed")
    page.until(f"{FRESH}.startsWith('stream down')")
    again = page.paused()
    page("Fetch.continueRequest", requestId=again["requestId"])
    page("Fetch.disable")
    page.until(f"{FRESH}.startsWith('live')")
    sent = {"Idempotency-Key": "l"}
    page.owner.post("/v1/machines", json={"name": "late"}, headers=sent)
    page.until("document.getElementById('feed').textContent.includes('late')")


ROWS = "document.querySelectorAll('tr[data-machine]').length"
DRAIN = "!!document.querySelector('[data-yes=Drain]')"


def test_a_live_refresh_replaces_the_counts_and_the_host_controls(page):
    page.owner.post("/v1/admin/drain", json={}, headers={"Idempotency-Key": "d"})
    signed_in(page)
    assert not page.js(DRAIN)
    sent = {"Idempotency-Key": "r"}
    page.owner.post("/v1/admin/drain", json={"resume": True}, headers=sent)
    running(page.owner, "first", **{"Idempotency-Key": "f"})
    page.until(f"{ROWS} === 1")
    tab = "document.querySelector('[data-tab=machines] .num').textContent"
    assert page.js(tab) == "1"
    assert page.js(DRAIN)
    assert not page.js("document.getElementById('banner').textContent")
    assert "Draining" not in page.js("document.getElementById('needs').innerText")
    assert page.js("document.querySelector('.pills b').textContent") == "1"
    page.owner.post("/v1/admin/drain", json={}, headers={"Idempotency-Key": "d2"})
    page.until("document.getElementById('banner').textContent.includes('Draining')")
    assert not page.js(DRAIN)


def test_an_older_refresh_never_replaces_a_newer_one(page):
    signed_in(page)
    old = page.owner.get("/").text
    running(page.owner, "new", **{"Idempotency-Key": "n"})
    new = page.owner.get("/").text
    page.js("window.held = []; window.fetch = () => new Promise((r) => held.push(r));"
            "window.runs = [refresh(), refresh()]")  # fmt: skip
    sleep(2.1)
    for i, text in ((1, new), (0, old)):
        settle = f"held[{i}](new Response({json.dumps(text)})); runs[{i}]"
        page("Runtime.evaluate", expression=settle, awaitPromise=True)
        assert page.js(ROWS) == 1
        assert page.js(FRESH).endswith(("2s", "2s old", "3s", "3s old"))


def test_a_phone_shows_when_the_stream_is_down(page, monkeypatch):
    monkeypatch.setattr(wire, "gethostname", lambda: "build-07.tail1234.ts.net")
    phone = {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True}
    page("Emulation.setDeviceMetricsOverride", **phone)
    page("Fetch.enable", patterns=[{"urlPattern": "*/v1/events/stream*"}])
    signed_in(page)
    first = page.paused()
    page("Fetch.failRequest", requestId=first["requestId"], errorReason="Failed")
    page.until(f"{FRESH}.includes('down')")
    box = "document.getElementById('fresh').getBoundingClientRect()"
    left, right, width = page.js(f"(b => [b.left, b.right, b.width])({box})")
    assert width > 0 and 0 <= left and right <= 390
    assert page.js("document.documentElement.scrollWidth") <= 390
    inside = "[...document.querySelectorAll('.bar > *')].map(e => e.offsetHeight <= 48)"
    assert all(page.js(inside))


def test_an_event_shows_in_the_activity_when_the_page_cannot_be_read(page):
    signed_in(page)
    page.until(f"{FRESH}.startsWith('live')")
    page.js(
        "(real => { window.fetch = (url, sent) => url === '/' ?"
        " Promise.reject(new TypeError()) : real(url, sent); })(fetch)"
    )
    sent = {"Idempotency-Key": "u"}
    page.owner.post("/v1/machines", json={"name": "unread"}, headers=sent)
    page.until("document.getElementById('feed').textContent.includes('creating')")
    assert page.js(ROWS) == 0


def test_a_phone_shows_the_datas_age_while_the_stream_is_up(page):
    phone = {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True}
    page("Emulation.setDeviceMetricsOverride", **phone)
    signed_in(page)
    page.until(f"{FRESH}.includes('live')")
    seen = page.js("document.getElementById('fresh').innerText").strip()
    assert seen.endswith("s") and seen[:-1].isdigit(), seen


def test_open_and_desktop_open_sign_in_from_the_file_handed_to_the_browser(
    page, monkeypatch
):  # fmt: skip
    running(page.owner, "desk", **{"Idempotency-Key": "a"})
    handed = []
    monkeypatch.setattr(cli, "removed_later", handed.append)
    monkeypatch.setattr(cli.webbrowser, "open", lambda u: page("Page.navigate", url=u))
    client = Client(page.url, "hbo_t")
    cli.open_page(client, argparse.Namespace(json=True))
    page.until("!!document.getElementById('pool')")
    assert page.js("location.href") == f"{page.url}/"
    page("Network.clearBrowserCookies")
    desktop.open_screen(client, argparse.Namespace(machine="desk", json=True))
    page.until("!!document.getElementById('screen')")
    assert page.js("location.href") == f"{page.url}/m/desk/screen"
    assert [held.suffix for held in handed] == [".html", ".html"]


def test_keyboard_focus_survives_repeated_refreshes(tmp_path):
    script = (Path(__file__).parents[2] / "hostbox/web/pool.js").read_text()
    html = tmp_path / "focus.html"
    html.write_text("""
    <input id="filter"><div id="fresh"></div><table id="machines" data-live>
    <tbody><tr data-machine="a"><td class="name"><a href="#">a</a></td></tr>
    <tr data-machine="b"><td class="name"><button data-do="stop">b</button></td></tr>
    </tbody></table><script>
    """ + script + """
    document.body.id = "pool";
    sampled = () => {};
    const table = document.querySelector("table");
    const reversed = [...table.rows].reverse().map(row => row.outerHTML).join("");
    window.fetch = async () => ({ ok: true, text: async () =>
      '<table id="machines" data-live><tbody>'
      + reversed + '</tbody></table><div id="pool"></div>' });
    (async () => {
      for (const selector of ["button", "a"]) {
        document.querySelector(selector).focus();
        for (let i = 0; i < 2; i++) {
          await refresh();
          if (document.activeElement !== document.querySelector(selector)
              || table.rows[0].dataset.machine !== "a") return;
        }
      }
      document.body.id = "passed";
    })();
    </script>""")
    out = subprocess.check_output(
        [CHROME, "--headless=new", "--no-first-run", "--disable-background-networking",
         "--use-mock-keychain", f"--user-data-dir={tmp_path / 'profile'}",
         "--dump-dom", html.as_uri()], text=True, timeout=25,
    )
    assert '<body id="passed">' in out


STOP = "#machines [data-do]"
REVOKE = "#tokens [data-do]"
REAP = "[data-yes='Reap now']"
DRAIN_BUTTON = "[data-yes='Drain']"


@pytest.fixture
def delayed(page, request):
    running(page.owner, "first", **{"Idempotency-Key": "a"})
    page.direct = getattr(request, "param", "Reap now")
    if page.direct == "Resume":
        page.owner.post("/v1/admin/drain", json={}, headers={"Idempotency-Key": "d"})
    signed_in(page)
    page.js("""
    document.querySelector('#tokens').innerHTML = `
      <table><tbody><tr data-token="demo"><td>
      <button data-do="DELETE /v1/admin/tokens/demo" data-again="1"
        data-ask="Revoke demo?"
        data-yes="Revoke" data-stops="Revoke and stop">
        Revoke</button></td></tr></tbody></table>`;
    window.sent = [];
    const original = window.fetch;
    const actions = new Set([...document.querySelectorAll('[data-do]')]
      .map(button => button.dataset.do));
    window.fetch = (path, opts = {}) => {
      if (path === '/') {
        const snapshot = document.documentElement.cloneNode(true);
        if (window.completed) snapshot.querySelector('#machines').textContent =
          'Stopped';
        return Promise.resolve({ok: true, text: async () => snapshot.outerHTML});
      }
      if (!actions.has(opts.method + ' ' + path)) return original(path, opts);
      return new Promise((resolve, reject) => {
        const signal = opts.signal;
        signal.throwIfAborted();
        signal.addEventListener('abort', () => reject(signal.reason), {once:true});
        window.sent.push({resolve, path, method: opts.method, body: opts.body,
                          key: opts.headers['Idempotency-Key']});
      });
    };
    """)
    return page


def settle(tab, expression):
    tick = "; new Promise(r => setTimeout(r, 0))"
    result = tab("Runtime.evaluate", expression=expression + tick, awaitPromise=True)
    assert "exceptionDetails" not in result


def activate(tab, selector):
    tab.js(f"document.querySelector({json.dumps(selector)}).focus()")
    for kind in ("keyDown", "keyUp"):
        tab("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter",
            windowsVirtualKeyCode=13, text="\r" if kind == "keyDown" else "")


def test_delayed_success_preserves_the_new_retry(delayed):
    tab = delayed
    activate(tab, STOP)
    activate(tab, "#yes")
    tab.click("[data-tab=tokens]")
    activate(tab, REVOKE)
    activate(tab, "#also")
    settle(tab, "sent[1].resolve(null)")
    tab.until("document.getElementById('yes').textContent === 'Try again'")
    settle(tab, "window.completed = true; sent[0].resolve({ok:true})")
    assert tab.js("document.querySelector('#machines')?.textContent") == "Stopped"
    assert tab.js("document.activeElement.id") == "no"
    for i in (2, 3):
        activate(tab, "#yes")
        settle(tab, f"sent[{i}].resolve(null)")
    assert tab.js("sent.length") == 4
    assert tab.js("sent.slice(1).every(x => x.path === '/v1/admin/tokens/demo' && "
                  "x.method === 'DELETE' && x.key && x.key === sent[1].key && "
                  "x.body === sent[1].body && JSON.parse(x.body).stopMachines)")
    activate(tab, "#no")
    assert tab.js("document.activeElement.matches('#tokens [data-do]')")


@pytest.mark.parametrize("answer", ["null", "{ok:true}"])
def test_a_late_response_leaves_the_new_confirmation_alone(delayed, answer):
    tab = delayed
    activate(tab, STOP)
    activate(tab, "#yes")
    tab.click("[data-tab=tokens]")
    activate(tab, REVOKE)
    settle(tab, f"sent[0].resolve({answer})")
    assert tab.js(ASKED) == "Revoke demo?"
    assert tab.js("document.activeElement.id") == "no"
    activate(tab, "#no")
    assert tab.js("document.activeElement.matches('#tokens [data-do]')")
    settle(tab, "refresh()")
    assert tab.js("document.activeElement.matches('#tokens [data-do]')")
    assert tab.js("sent.length") == 1


def test_direct_action_retires_the_previous_cancel(delayed):
    tab = delayed
    activate(tab, STOP)
    activate(tab, REAP)
    settle(tab, "refresh()")
    assert tab.js("document.activeElement.dataset.yes") == "Reap now"
    assert tab.js("document.getElementById('ask').hidden")
    settle(tab, "sent[0].resolve(null)")
    assert tab.js("!document.getElementById('ask').hidden")
    assert UNKNOWN in tab.js(ASKED)
    assert tab.js("sent.length === 1 && document.getElementById('yes').hidden")
    assert tab.js("document.activeElement.id") == "no"
    activate(tab, "#no")
    assert tab.js("document.activeElement.dataset.yes") == "Reap now"


def test_dismiss_during_error_body_and_return_after_refresh(delayed):
    tab = delayed
    for selector in (STOP, DRAIN_BUTTON):
        activate(tab, selector)
        assert tab.js("document.activeElement.id") == "no"
        activate(tab, "#yes")
        assert tab.js("document.activeElement.id") == "no"
        body = "new Promise(r => window.finish = r)"
        settle(tab, f"sent.at(-1).resolve({{json: () => {body}}})")
        settle(tab, "refresh()")
        activate(tab, "#no")
        assert tab.js(f"document.activeElement.matches({json.dumps(selector)})")
        settle(tab, "finish({error: {message: 'late'}})")
        assert tab.js("document.getElementById('ask').hidden")
    assert tab.js("sent.length") == 2


def test_drain_is_not_retried_and_double_activation_does_not_resend(delayed):
    tab = delayed
    activate(tab, DRAIN_BUTTON)
    activate(tab, "#yes")
    tab.js("document.getElementById('yes').click()")
    settle(tab, "sent[0].resolve(null)")
    assert tab.js("sent.length === 1 && document.getElementById('yes').hidden")
    activate(tab, "#no")
    activate(tab, REAP)
    activate(tab, REAP)
    settle(tab, "sent[1].resolve({json: async () => ({error:{message:'refused'}})})")
    assert tab.js(ASKED) == "refused"
    assert tab.js("sent.length === 2 && document.getElementById('yes').hidden")


@pytest.mark.parametrize(
    "clipboard", ["undefined", "{writeText: () => Promise.reject()}"]
)
def test_copy_without_permission(page, clipboard):
    page.owner.post("/v1/admin/drain", json={}, headers={"Idempotency-Key": "d"})
    signed_in(page)
    page.js(f"Object.defineProperty(navigator, 'clipboard', {{value: {clipboard}}})")
    page.click("[data-copy]")
    page.until("document.querySelector('[data-copy]').textContent === 'Select it'")


@pytest.mark.parametrize("delayed", ["Reap now", "Resume"], indirect=True)
@pytest.mark.parametrize("message", ["refused", UNKNOWN])
def test_direct_feedback_after_tab_change(delayed, message):
    tab = delayed
    action = tab.direct
    tab.js("window.deadline = new AbortController(); "
           "const timeout = AbortSignal.timeout.bind(AbortSignal); "
           "AbortSignal.timeout = ms => ms === 30000 ? deadline.signal : timeout(ms)")
    activate(tab, f"[data-yes='{action}']")
    tab.click("[data-tab=tokens]")
    if message == UNKNOWN:
        settle(tab, "deadline.abort()")
    else:
        settle(tab, "sent[0].resolve({json:async()=>({error:{message:'refused'}})})")
    assert tab.js("!document.getElementById('ask').hidden")
    assert message in tab.js(ASKED)
    assert tab.js("document.activeElement.id") == "no"
    activate(tab, "#no")
    assert tab.js("document.activeElement.dataset.yes") == action


@pytest.fixture
def pause_stream(page):
    page("Fetch.enable", patterns=[{"urlPattern": "*/v1/events/stream*"}])


def test_direct_pending_across_reconnect_and_new_prompt(pause_stream, delayed):
    tab = delayed
    activate(tab, REAP)
    tab("Fetch.failRequest", requestId=tab.paused()["requestId"], errorReason="Failed")
    tab("Fetch.continueRequest", requestId=tab.paused()["requestId"])
    tab("Fetch.disable")
    tab.until(f"{FRESH}.startsWith('live')")
    tab.click("[data-tab=tokens]")
    activate(tab, REVOKE)
    settle(tab, "sent[0].resolve(null)")
    assert tab.js("sent.length") == 1
    assert tab.js(ASKED) == "Revoke demo?"
    assert tab.js("document.activeElement.id") == "no"


@pytest.mark.parametrize("width", [320, 1440])
def test_cancel_without_visible_opener(delayed, width):
    tab = delayed
    tab("Emulation.setDeviceMetricsOverride", width=width, height=750,
        deviceScaleFactor=1, mobile=False)
    activate(tab, STOP)
    assert tab.js("document.activeElement.id") == "no"
    if width == 320:
        settle(tab, "window.completed = true; refresh()")
        fallback = "[data-tab=machines]"
    else:
        tab.js("filter.value = 'missing'; filter.dispatchEvent(new Event('input'))")
        fallback = "#filter"
    activate(tab, "#no")
    assert tab.js(f"document.activeElement.matches('{fallback}') && "
                  "document.activeElement.getClientRects().length > 0")


def test_refresh_removes_focused_stop_on_phone(delayed):
    tab = delayed
    tab("Emulation.setDeviceMetricsOverride", width=320, height=750,
        deviceScaleFactor=1, mobile=False)
    tab.js(f"document.querySelector('{STOP}').focus()")
    assert tab.js(f"document.activeElement.matches('{STOP}')")
    settle(tab, "window.completed = true; refresh()")
    assert tab.js("document.activeElement.matches('[data-tab=machines]') && "
                  "document.activeElement.getClientRects().length > 0")
