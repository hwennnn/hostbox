"""A person taking over on hostbox mcp alone, with no model, run by journey.sh
--takeover: the agent reaches a password it cannot type, asks for a person, and hands
them a watch link; a person (tests/journey/person.py) opens it, takes control, types
the password and a run of keys, and hands back; the agent carries on and sends."""

import json
import random
import re
import statistics
import string
import threading
import time
from contextlib import nullcontext

from browser_journey import BrowserJourney
from desktop_journey import Refused, look, main
from person import Person

SERVE = r"""import http.server, urllib.parse
FORM = b'''<!doctype html><title>takeover form</title><style>body{margin:0}
*{font:32px monospace;position:fixed;box-sizing:border-box;margin:0;width:100%}
#n{top:0;width:50%;height:10vh}
button{top:0;left:50%;width:50%;height:10vh}#p{top:10vh;height:35vh}
#k{top:45vh;height:55vh;caret-color:transparent;resize:none}</style>
<form onsubmit="return go()"><input aria-label=Name id=n><button>Send</button>
<input aria-label=Password id=p type=password onfocus="r('focus p')">
<textarea aria-label=Keys id=k onfocus="r('focus k')"></textarea></form>
<script>function r(e){fetch('/?e='+encodeURIComponent(e))}
function f(s){let h=0x811c9dc5;for(const c of s){h^=c.charCodeAt(0);
h=Math.imul(h,0x01000193)>>>0}return h.toString(16).padStart(8,'0')}
function go(){r('sent '+n.value+' '+p.value.length+' '+f(p.value));return false}
</script>'''
class Page(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        said = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        with open('log', 'a') as log: log.write(said.get('e', ['visit'])[0] + '\n')
        self.send_response(200); self.end_headers(); self.wfile.write(FORM)
server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Page)
open('port', 'w').write(str(server.server_port))
server.serve_forever()
"""
WANT = {"name": r'textbox "Name" \[(e\d+)\]', "send": r'button "Send" \[(e\d+)\]',
        "password": r"textbox \[(e\d+)\] \(password",
        "keys": r'textbox "Keys" \[(e\d+)\]'}  # fmt: skip
WHERE = {"p": 0.38, "k": 0.75}  # in each field whatever height the browser's bars take
REASON = "Type the password for the form"
KEYS = 120  # each timed from its press to the next update over the field's rows
HOLD = 35  # seconds the person holds control, past the 30 s a lapse would take


def fnv(text: str) -> str:
    """What the page logs of the password: FNV-1a, so the log never holds it."""
    h = 0x811C9DC5
    for char in text:
        h = ((h ^ ord(char)) * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"


def spread(times: list[float]) -> str:
    ms = sorted(round(t * 1000) for t in times)
    p95 = ms[min(len(ms) - 1, round(0.95 * len(ms)) - 1)]
    return f"p50 {statistics.median(ms):.0f} ms, p95 {p95} ms, {ms[0]} to {ms[-1]}"


class TakeoverJourney(BrowserJourney):
    STEPS = tuple("create screen page ask open take type keys give carry delete"
                  .split())  # fmt: skip
    DISK = 1  # a desktop on a small Firecracker host's disk budget, beside its root
    PACE = (0.12, 0.25)  # seconds between one key showing and the next press
    LOOK = 60  # seconds each of the agent's desktop_status calls waits at most
    WAITER = True  # the agent waits on a hostbox mcp of its own token, as it acts
    EVERY, DRAWN = 0.5, 600  # seconds between screenshots, and for the first drawn

    def __init__(self, *args):
        super().__init__(*args)
        self.lock, self.screens, self.typed = threading.Lock(), [], ""
        self.person = self.waited = self.taken = self.awake = None
        self.waiter, self.over = self.clients.get("wait", self.agent), threading.Event()
        self.answers = []  # every answer the agent read, checked for the password

    def on(self, client, name: str, **arguments):
        shared = client is self.agent or self.waiter is self.agent
        with self.lock if shared else nullcontext():  # one call at a time on each
            said = super().on(client, name, **arguments)
            if client in (self.agent, self.waiter) and not isinstance(said, bytes):
                self.answers.append(json.dumps(said))
            return said

    def screen(self):
        """How soon after desktop_start a person sees more than one colour, at the
        vCPUs a create that names none gets: the template's, or what the host has."""
        began, size, shots = time.monotonic(), super().screen(), 1
        listed = self.agent.tool("list_templates")["templates"]
        asks = next(t.get("vcpus", 1) for t in listed if t["id"] == "desktop")
        has = self.on(self.agent, "get_machine")["spec"]["vcpus"]
        # Drawn: the PNG's filtered rows hold 32 byte values or more, which one
        # colour never does and Chromium's window always does.
        while (held := look(self.on(self.agent, "desktop_screenshot"))[2]) < 32:
            if time.monotonic() - began > self.DRAWN:
                break
            time.sleep(self.EVERY)
            shots += 1
        if (took := time.monotonic() - began) > self.DRAWN:
            raise TimeoutError(f"the screen was not drawn {self.DRAWN} s after "
                               f"desktop_start, {held} byte values")  # fmt: skip
        given = "as" if has == asks else "where"
        given += f" the template asks{f' {asks}' * (has != asks)}"
        return (f"{size}, {has} vCPUs {given}, first drawn {took:.1f} s after "
                f"desktop_start, {shots} screenshots")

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

    def ask(self):
        """The agent fills what it can, asks for a person, and gets the link; then
        it waits in a thread of its own, as desktop_request_human tells it to."""
        self.snapshot()
        self.browse("type", ref=self.refs["name"], text=self.word)
        asked = self.on(self.agent, "desktop_request_human", reason=REASON)
        assert (asked.get("humanRequested") or {}).get("reason") == REASON, asked
        self.link = self.on(self.agent, "desktop_view")["url"]
        self.waited = threading.Thread(target=self.wait_turn, daemon=True)
        self.waited.start()
        return f"controller {asked['controller']}, link {self.link.split('#')[0]}"

    def wait_turn(self):
        """Waits in desktop_status until no one is asked, then reads the page."""
        self.admitted = self.carried = None
        while self.carried is None and not self.over.is_set():
            said = self.on(self.waiter, "desktop_status", wait_seconds=self.LOOK)
            if said.get("humanRequested"):
                continue
            self.awake = self.awake or time.monotonic()
            try:
                self.carried, self.admitted = self.shot(), time.monotonic()
            except Refused as refused:
                if refused.answer.get("code") != "control_held":
                    self.carried = refused
                time.sleep(refused.answer.get("retryAfterSeconds", 5))

    def open(self):
        self.person = Person(self.link)
        began = time.monotonic()
        self.person.sign_in()
        self.screens.append(watch := self.person.screen(view_only=True))
        took, size = watch.first() - began, f"{watch.width}x{watch.height}"
        return f"link open to first frame {took * 1000:.0f} ms, {size}"

    def take(self):
        """As the page does: the takeover, a control connection, then no view-only."""
        self.taken = began = time.monotonic()
        said = self.person.desktop("takeover")
        assert said["controller"] == "human" and said.get("yours"), said
        answered = time.monotonic()
        self.screens.append(hand := self.person.screen(view_only=False))
        live = hand.first()
        self.screens.pop(0).close()
        try:
            raise AssertionError(f"the agent read the page: {self.shot()['url']}")
        except Refused as refused:
            held = refused.answer
        assert held.get("code") == "control_held", held
        return (f"takeover answered in {(answered - began) * 1000:.0f} ms, input "
                f"accepted {(live - began) * 1000:.0f} ms after the click; the agent "
                f"is control_held, retry after {held.get('retryAfterSeconds')} s")

    def click(self, field: str):
        hand, seen = self.screens[0], self.log(self.agent).count(f"focus {field}")
        hand.click(hand.width // 2, int(hand.height * WHERE[field]))
        self.log(self.agent, lambda out: out.count(f"focus {field}") > seen, 30)

    def type(self):
        self.click("p")
        for char in self.secret:
            self.screens[0].key(ord(char))
        return f"{len(self.secret)} characters typed into the password field"

    def keys(self):
        hand = self.screens[0]
        self.click("k")
        hand.quiet(1.0)  # the click's own repaint
        assert (idle := hand.quiet(2.0)) == 0, f"{idle} updates in 2 s, nothing typed"
        times, alphabet, later = [], string.ascii_lowercase + string.digits, 0
        below = int(hand.height * (WHERE["k"] - 0.2))
        for _ in range(KEYS):
            self.typed += (char := random.choice(alphabet))
            hand.ready()
            began = time.monotonic()
            hand.key(ord(char))
            hand.update(began + 30, below)  # the field's rows: bars above can redraw
            times.append(time.monotonic() - began)
            later += hand.quiet(random.uniform(*self.PACE))  # none answers the next
        return f"{KEYS} keys, press to drawn: {spread(times)}; {later} other updates"

    def give(self):
        time.sleep(max(0, HOLD - (time.monotonic() - self.taken)))
        held = self.person.desktop("status")
        assert held["controller"] == "human" and held.get("yours"), f"lapsed: {held}"
        began = time.monotonic()
        said = self.person.desktop("handback")
        assert said["controller"] == "agent", said
        answered = time.monotonic()
        self.screens.append(self.person.screen(view_only=True))
        self.screens.pop(0).close()
        self.waited.join(60)
        assert self.admitted, f"the agent was not admitted: {self.carried}"
        return (f"held {began - self.taken:.0f} s with no lapse; handback answered in "
                f"{(answered - began) * 1000:.0f} ms; the agent's desktop_status wait "
                f"answered {(self.awake - began) * 1000:.0f} ms after it, and its next "
                f"call admitted {(self.admitted - began) * 1000:.0f} ms after it")

    def carry(self):
        """The agent reads the page the person left and sends it; the password
        reaches the page and never the agent's answers."""
        assert self.secret not in json.dumps(self.carried), "the password shown"
        shown = self.carried["snapshot"]
        assert f'[{self.refs["keys"]}]: "{self.typed}"' in shown, (
            f"keys sent {self.typed!r}, the field shows {shown[-300:]!r}")  # fmt: skip
        asked = self.on(self.agent, "desktop_status")
        assert asked.get("humanRequested") is None, f"still asked: {asked}"
        self.browse("click", ref=self.refs["send"])
        sent = f"sent {self.word} {len(self.secret)} {fnv(self.secret)}"
        self.log(self.agent, lambda out: sent in out.splitlines(), self.WAIT)
        shown = [i for i, said in enumerate(self.answers) if self.secret in said]
        assert not shown, f"the password is in {len(shown)} of the agent's answers"
        return (f"{len(self.typed)} keys read back as sent, none lost or repeated; "
                "the password reached the page and no answer of the agent's")

    def delete(self):
        self.over.set()  # a journey that failed leaves its agent waiting no longer
        self.waited and self.waited.join(self.LOOK + 30)
        [each.close() for each in self.screens]
        super().delete()


if __name__ == "__main__":
    main(TakeoverJourney)
