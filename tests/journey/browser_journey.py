"""The agent's browser journey by reference on hostbox mcp alone, with no model, run
by journey.sh --browser; JOURNEY_LOCAL says the host's loopback link opens here."""

import json
import os
import re
import time
import urllib.error
import urllib.request
from secrets import token_hex
from urllib.parse import urlsplit

from desktop_journey import Aside, Journey, Refused, main

SERVE = r"""import http.server, urllib.parse
FORM = b'''<!doctype html><title>journey form</title>
<form onsubmit="return go()"><input aria-label=Name id=f>
<input aria-label=Password id=p type=password><button>Send</button></form>
<a href=/two target=_blank>Second tab</a><p id=l>not yet</p><script>function go(){
l.textContent='sent '+f.value;fetch('/?e='+encodeURIComponent('sent '+f.value+' '+
p.value));return false}</script>'''
TWO = b'<!doctype html><title>two</title><p>the second tab'
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        url = urllib.parse.urlsplit(self.path); two = url.path == '/two'
        said = urllib.parse.parse_qs(url.query).get('e', ['two' if two else 'visit'])
        with open('log', 'a') as log: log.write(said[0] + '\n')
        self.send_response(200); self.end_headers()
        self.wfile.write(TWO if two else FORM)
server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page)
open('port', 'w').write(str(server.server_port))
server.serve_forever()
"""
WANT = {"name": r'textbox "Name" \[(e\d+)\]', "send": r'button "Send" \[(e\d+)\]',
        "password": r"textbox \[(e\d+)\] \(password",  # no name, no value
        "link": r'link "Second tab" \[(e\d+)\]'}  # fmt: skip
UP, PAUSE, LOOPBACK = "ended with 1", 2, ("127.0.0.1", "localhost", "::1")


def fetch(method: str, url: str, body=None, headers=None) -> tuple[int, str]:
    """The status and the cookie it set, of one request from this client."""
    sent = {"Content-Type": "application/json"} | (headers or {})
    asked = urllib.request.Request(url, body and json.dumps(body).encode(), sent,
                                   method=method)  # fmt: skip
    try:
        with urllib.request.urlopen(asked, timeout=30) as answer:
            return answer.status, answer.headers.get("Set-Cookie", "")
    except urllib.error.HTTPError as error:
        return error.code, ""


class BrowserJourney(Journey):
    STEPS = ("create", "screen", "page", "snapshot", "type", "click", "tab", "stale",
             "suspend", "wake", "view", "delete")  # fmt: skip
    WAIT = 30  # seconds for a click to reach the page's log

    def __init__(self, *args):
        super().__init__(*args)
        self.secret, self.refs, self.url = f"pw{token_hex(6)}", {}, None

    def browse(self, name: str, **arguments):
        return self.on(self.agent, f"browser_{name}", **arguments)

    def shot(self) -> dict:
        page = self.browse("snapshot")
        assert self.secret not in json.dumps(page), "a snapshot shows the password"
        return page

    def until_up(self, call, seconds=600):
        """The broker answers once Chromium is up: seconds after desktop_start."""
        end = time.monotonic() + seconds
        while True:
            try:
                return call()
            except Refused as refused:
                late = time.monotonic() > end
                if late or UP not in str(refused.answer.get("message")):
                    raise
                time.sleep(PAUSE)

    def page(self):
        self.url = f"http://127.0.0.1:{self.serve(self.agent, SERVE)}/"
        went = self.until_up(lambda: self.browse("navigate", url=self.url))
        self.log(self.agent, lambda out: "visit" in out, 30)
        return f"{went['title']!r}, loading {went['loading']}"

    def snapshot(self):
        shown = self.shot()["snapshot"]
        found = {k: re.search(f"^ *- {v}", shown, re.M) for k, v in WANT.items()}
        assert all(found.values()), f"no ref for {found}: {shown[:400]!r}"
        self.refs = {want: m[1] for want, m in found.items()}
        return " ".join(f"{want} [{ref}]" for want, ref in self.refs.items())

    def type(self):
        self.browse("type", ref=self.refs["name"], text=self.word)
        self.browse("type", ref=self.refs["password"], text=self.secret)
        shown = self.shot()["snapshot"]
        assert f'[{self.refs["name"]}]: "{self.word}"' in shown, shown[:400]
        assert f'- textbox [{self.refs["password"]}] (password' in shown, shown[:400]
        return f"the field reads {self.word!r}, the password field shows no value"

    def until(self, client, cmd: str, ok, seconds: float) -> str:
        """The page's log holds the password, and a late step quotes the log."""
        try:
            return super().until(client, cmd, ok, seconds)
        except TimeoutError as late:
            raise TimeoutError(str(late).replace(self.secret, "<password>")) from None

    def click(self):
        self.browse("click", ref=self.refs["send"])
        sent = f"sent {self.word} {self.secret}"
        self.log(self.agent, lambda out: sent in out.splitlines(), self.WAIT)
        took = time.monotonic() - self.began
        return f"the page took both, the first click by ref {took:.2f}s after create"

    def tab(self):
        self.browse("click", ref=self.refs["link"])
        self.log(self.agent, lambda out: "two" in out.splitlines(), self.WAIT)
        tabs = self.shot()["tabs"]
        two = [t for t in tabs if t["url"].endswith("/two") and not t["current"]]
        assert len(tabs) == 2 and two, f"tabs {tabs}"
        self.browse("tab", tab=two[0]["id"], action="select")
        page = self.shot()
        assert page["url"].endswith("/two") and "second tab" in page["snapshot"], page
        left = self.browse("tab", tab=two[0]["id"], action="close")["tabs"]
        assert [(t["url"], t["current"]) for t in left] == [(self.url, True)], left
        return f"{two[0]['id']} opened by the link, chosen, read, and closed"

    def stale(self):
        self.browse("navigate", url=self.url)
        try:
            self.browse("click", ref=self.refs["send"])
        except Refused as refused:
            said = refused.answer
            assert said.get("code") == "operation_conflict", refused
            assert "browser_snapshot" in said.get("next", ""), refused
            return f"[{self.refs['send']}] after a navigation: {said['next']}"
        raise AssertionError(f"[{self.refs['send']}] still clicked after a navigation")

    def wake(self):
        """One browser tool wakes a stopped machine and leads to desktop_start, and the
        page open before the stop is open after it. The stop comes at once after the
        suspend step's resume, when Chromium quits slowest."""
        began = time.monotonic()
        self.on(self.agent, "stop_machine")
        stopped = time.monotonic() - began
        try:
            raise AssertionError(f"with no screen a snapshot said {self.shot()}")
        except Refused as refused:
            said, woke = refused.answer, refused.answer.get("woke") or {}
        then = said.get("next", "")
        assert said.get("code") == "desktop_not_running", f"{said}"
        assert woke.get("type") == "start" and "desktop_start" in then, f"{said}"
        self.on(self.agent, "desktop_start")
        url = self.until_up(self.shot)["url"]
        assert url == self.url, f"after the wake the tab reads {url!r}"
        return (f"stop_machine took {stopped:.2f}s; "
                f"browser_snapshot woke it by start in {woke['waitedMs']} ms: "
                f"desktop_not_running ({then}); desktop_start; browser_snapshot reads "
                f"{url!r} again")  # fmt: skip

    def suspend(self):
        """Where the host can suspend, one browser tool resumes a suspended machine with
        no desktop_start, its tabs and an unsent field as they were."""
        host = self.agent.tool("get_host")
        if not host["capabilities"]["suspend"]:
            kind = host["runtime"]["kind"]
            raise Aside(f"get_host says {kind} cannot suspend a machine")
        self.browse("navigate", url=self.url)
        self.snapshot()
        seen = self.log(self.agent).count("two")
        self.browse("click", ref=self.refs["link"])
        self.log(self.agent, lambda out: out.count("two") > seen, self.WAIT)
        self.browse("type", ref=self.refs["name"], text=(unsent := f"u{self.word}"))
        self.on(self.agent, "suspend_machine")
        began = time.monotonic()
        page, took = self.shot(), time.monotonic() - began
        woke, tabs = page.get("woke") or {}, page["tabs"]
        assert woke.get("type") == "resume", f"the snapshot woke {woke}"
        held = sorted(t["url"] for t in tabs)
        assert page["url"] == self.url and held == [self.url, self.url + "two"], tabs
        typed = f'[{self.refs["name"]}]: "{unsent}"'
        assert typed in page["snapshot"], f"no {typed}: {page['snapshot'][:400]!r}"
        two = next(t["id"] for t in tabs if not t["current"])
        self.browse("tab", tab=two, action="close")
        return (f"browser_snapshot woke it by resume in {woke['waitedMs']} ms and "
                f"answered in {took:.2f}s: {len(tabs)} tabs, the unsent field reads "
                f"{unsent!r}")  # fmt: skip

    def view(self):
        url = urlsplit(self.on(self.agent, "desktop_view")["url"])
        base, page = f"{url.scheme}://{url.netloc}", url.path
        if url.hostname in LOOPBACK and not os.environ.get("JOURNEY_LOCAL"):
            return f"{page}: a loopback link opens only on the host, not from here"
        status, _ = fetch("GET", base + page)
        assert status == 200, f"{page} answered {status}"
        ask = {"code": url.fragment}, {"Origin": base}
        status, cookie = fetch("POST", f"{base}/v1/session", *ask)
        named = re.match(r"hostbox_link_[0-9a-f]{8}=", cookie)
        assert status == 204 and named, f"its code said {status}"
        again, _ = fetch("POST", f"{base}/v1/session", *ask)
        assert again == 401, f"the code a second time said {again}, not 401"
        return f"{page} answered 200, its code signed in once, spent: {again}"


if __name__ == "__main__":
    main(BrowserJourney)
