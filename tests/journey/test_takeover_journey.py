import json
import re
import struct
import threading
import time
import zlib
from functools import partial
from types import SimpleNamespace as Client

import browser_journey
import takeover_journey
from desktop_journey import HOME, run
from takeover_journey import TakeoverJourney
from test_browser_journey import Guest, refused
from test_desktop_journey import PNG

ROWS = zlib.compress(bytes(64 * 121))  # 64 rows of 120 black pixels, filter 0
FLAT = PNG[:33] + struct.pack(">I", len(ROWS)) + b"IDAT" + ROWS + bytes(4)

KEYS = '\n- textbox "Keys" [{}]{}'


class Desk(Guest):
    """The browser journey's desktop, with control a person takes and gives back."""

    def __init__(self, wrong=""):
        super().__init__()
        self.wrong, self.controller, self.asked, self.keys = wrong, "agent", None, ""
        self.flat = 3  # screenshots of one colour before the browser draws

    def say(self, line: str):  # the form logs a hash of the password, as the page does
        if line.startswith("sent "):
            line = f"sent {self.name} {len(self.password)} "
            line += takeover_journey.fnv(self.password)
        super().say(line)

    def page(self) -> dict:
        page = super().page()
        value = f': "{self.keys}"' * bool(self.keys)
        page["snapshot"] += KEYS.format(self.ref(5), value)
        return page

    def tool(self, scope: str, name: str, /, **a):
        if name == "list_templates":
            return {"templates": [{"id": "desktop", "desktop": True, "vcpus": 2}]}
        if name == "get_machine":
            return {"id": "m_1", "spec": {"vcpus": 1 if self.wrong == "small" else 2}}
        if name == "desktop_screenshot":
            self.flat -= self.wrong != "flat"
            return FLAT if self.flat >= 0 else PNG
        if name == "desktop_request_human":
            self.asked = {"reason": a["reason"]}
            return {"controller": self.controller, "humanRequested": self.asked}
        if name == "desktop_status":
            return {"controller": self.controller, "humanRequested": self.asked}
        if self.controller == "human" and name.startswith(("browser_", "desktop_")):
            refused("control_held", retryAfterSeconds=0)
        return super().tool(scope, name, **a)


class Person:
    """The viewer page as the journey drives it, on the stand-in desktop."""

    def __init__(self, desk: Desk, link: str):
        self.desk, self.field, self.width, self.height = desk, "", 1280, 800

    def sign_in(self):
        assert self.desk.fetch("POST", "", {"code": "c0de"}, {"Origin": "o"})[0] == 204

    def desktop(self, action: str) -> dict:
        desk, yours = self.desk, not (self.desk.wrong == "lapse" and action == "status")
        if action == "takeover" and desk.wrong != "blind":
            desk.controller = "human"
        if action == "handback":
            desk.controller, desk.asked = "agent", None
        said = "human" if action == "takeover" else desk.controller  # blind: a lie
        return {"controller": said, "yours": yours}

    def screen(self, view_only: bool):
        return self

    def first(self) -> float:
        return time.monotonic()

    def click(self, x: int, y: int):
        self.field = "p" if y < 0.5 * self.height else "k"
        self.desk.say(f"focus {self.field}")

    def key(self, sym: int):
        if self.field == "p":
            self.desk.password += chr(sym)
        elif not (self.desk.wrong == "lost" and len(self.desk.keys) == 7):
            self.desk.keys += chr(sym)

    def ready(self):
        pass

    close = ready

    def update(self, deadline: float, below: int = 0) -> int:
        return 1

    def quiet(self, seconds: float) -> int:
        return 0


def journey(desk: Desk, capsys, monkeypatch):
    monkeypatch.setattr(browser_journey, "PAUSE", 0)
    monkeypatch.setattr(TakeoverJourney, "PACE", (0, 0))
    monkeypatch.setattr(TakeoverJourney, "LOOK", 0)
    monkeypatch.setattr(TakeoverJourney, "EVERY", 0)
    monkeypatch.setattr(takeover_journey, "HOLD", 0)
    monkeypatch.setattr(takeover_journey, "Person", partial(Person, desk))
    clients = {s: Client(tool=partial(desk.tool, s)) for s in ("own", "two", "all")}
    clients["wait"] = Client(tool=partial(desk.tool, "own"))
    done = run("jr-take-1", clients, (records := []).append, TakeoverJourney)
    assert not [t for t in threading.enumerate() if "wait_turn" in t.name], "it waits"
    return done, capsys.readouterr().out.splitlines(), records


def test_a_person_types_what_the_agent_cannot_and_it_carries_on(capsys, monkeypatch):
    desk = Desk()
    done, lines, records = journey(desk, capsys, monkeypatch)
    assert done and all(line.startswith("ok") for line in lines), lines
    assert tuple(line.split()[2].rstrip(":") for line in lines) == TakeoverJourney.STEPS
    said = {line.split()[2]: line for line in lines}
    assert "120 keys, press to drawn: p50" in said["keys:"] and "p95" in said["keys:"]
    assert "the agent is control_held" in said["take:"]
    drawn = r"screen: 1280x800, 2 vCPUs as the template asks, first drawn [\d.]+ s"
    assert re.search(drawn + " after desktop_start, 4 screenshots$", said["screen:"])
    assert "wait answered" in said["give:"] and "next call admitted" in said["give:"]
    assert len(desk.keys) == 120 and "none lost or repeated" in said["carry:"]
    hashed = takeover_journey.fnv(desk.password)
    sent = f"sent {desk.name} {len(desk.password)} {hashed}"
    assert sent in desk.files[f"{HOME}/log"]
    assert desk.password not in desk.files[f"{HOME}/log"]
    assert desk.password and not any(desk.password in json.dumps(p) for p in desk.shown)
    assert records == ["made machine:m_1", "removed machine:m_1"]


def test_a_key_lost_on_the_way_fails_the_journey(capsys, monkeypatch):
    done, lines, records = journey(Desk(wrong="lost"), capsys, monkeypatch)
    late = next(line for line in lines if line.startswith("FAILED"))
    assert not done and " carry: " in late and "keys sent" in late, lines
    assert records[-1] == "removed machine:m_1"


def test_control_that_lapses_while_the_person_types_fails(capsys, monkeypatch):
    done, lines, _ = journey(Desk(wrong="lapse"), capsys, monkeypatch)
    late = next(line for line in lines if line.startswith("FAILED"))
    assert not done and " give: " in late and "lapsed" in late, lines


def test_an_agent_that_still_reads_the_page_under_the_person_fails(capsys, monkeypatch):
    done, lines, _ = journey(Desk(wrong="blind"), capsys, monkeypatch)
    late = next(line for line in lines if line.startswith("FAILED"))
    assert not done and " take: " in late and "read the page" in late, lines



def test_the_password_in_any_answer_the_agent_reads_fails(capsys, monkeypatch):
    desk = Desk()
    say = desk.say
    desk.say = lambda line: say(line) or (  # a page that logs what was typed
        line.startswith("sent ") and Guest.say(desk, f"typed {desk.password}"))
    done, lines, _ = journey(desk, capsys, monkeypatch)
    late = next(line for line in lines if "carry:" in line)
    assert not done and "the password is in" in late, lines


def test_the_page_and_the_journey_hash_alike():
    assert takeover_journey.fnv("") == "811c9dc5"
    assert takeover_journey.fnv("a") == "e40c292c"  # FNV-1a's published value


def test_a_machine_given_fewer_vcpus_than_the_template_says_so(capsys, monkeypatch):
    done, lines, _ = journey(Desk(wrong="small"), capsys, monkeypatch)
    said = {line.split()[2]: line for line in lines}
    assert done and "1 vCPUs where the template asks 2" in said["screen:"], lines


def test_a_screen_that_stays_one_colour_fails_and_deletes(capsys, monkeypatch):
    monkeypatch.setattr(TakeoverJourney, "DRAWN", 0)
    done, lines, records = journey(Desk(wrong="flat"), capsys, monkeypatch)
    late = next(line for line in lines if line.startswith("FAILED"))
    assert not done and " screen: " in late and "not drawn" in late, lines
    assert records[-1] == "removed machine:m_1"


def test_a_screen_drawn_only_past_the_cap_fails(capsys, monkeypatch):
    # Review: a drawn screenshot that came after the cap passed.
    monkeypatch.setattr(TakeoverJourney, "DRAWN", -1)
    desk = Desk()
    desk.flat = 0
    done, lines, records = journey(desk, capsys, monkeypatch)
    late = next(line for line in lines if line.startswith("FAILED"))
    assert not done and " screen: " in late and "not drawn" in late, lines
    assert records[-1] == "removed machine:m_1"
