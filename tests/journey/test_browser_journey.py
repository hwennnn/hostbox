import json
from functools import partial
from types import SimpleNamespace as Client

import browser_journey
from browser_journey import BrowserJourney
from desktop_journey import HOME, Refused, run

FORM = '- textbox "Name" [{}]{}\n- textbox [{}] (password)\n- button "Send" [{}]\n'
FORM += '- link "Second tab" [{}]\n- text "not yet"'
LINK = "http://127.0.0.1:8817/m/m_1/screen"


def refused(code: str, **more):
    raise Refused(code, {"code": code, "retryable": False} | more)


class Guest:
    """A desktop whose browser acts by reference, and hostboxd's one-use link."""

    def __init__(self, leaks=False, wrong=""):
        self.wrong = wrong  # "tab": the link opens nothing; "wake", "spent": a 5xx
        self.leaks, self.files, self.shown, self.codes = leaks, {}, [], {"c0de"}
        self.doc, self.tabs, self.current, self.up, self.name = 0, [], "t1", 0, ""
        self.stopped, self.screen, self.password = False, False, ""

    def say(self, line: str):
        self.files[f"{HOME}/log"] = self.files.get(f"{HOME}/log", "") + line + "\n"

    def ref(self, n: int) -> str:
        return f"e{self.doc * 10 + n}"

    def page(self) -> dict:
        url = next(t["url"] for t in self.tabs if t["id"] == self.current)
        value, refs = f': "{self.name}"' * bool(self.name), map(self.ref, range(2, 5))
        text = FORM.format(self.ref(1), value, *refs)
        text = '- text "the second tab"' if url.endswith("/two") else text
        text += f'\n- text "{self.password}"' * self.leaks
        tabs = [t | {"current": t["id"] == self.current} for t in self.tabs]
        return {"url": url, "title": "t", "snapshot": text, "tabs": tabs}

    def fetch(self, method: str, url: str, body=None, headers=None):
        if method == "POST" and body["code"] in self.codes and headers["Origin"]:
            self.codes -= {body["code"]}
            return 204, "hostbox_link=1; HttpOnly"
        return (200 if url == LINK else 503 if self.wrong == "spent" else 401), ""

    def tool(self, scope: str, name: str, /, **a):
        cmd, woke, browser = a.get("cmd", ""), None, name.startswith("browser_")
        if name == "list_templates":
            return {"templates": [{"id": "desktop", "desktop": True}]}
        if name == "create_machine":
            return {"id": "m_1", "name": a["name"], "state": "running"}
        if name in ("stop_machine", "start_machine"):
            self.stopped, self.tabs, self.screen = name == "stop_machine", [], False
        if self.stopped and browser and self.wrong == "wake":
            refused("internal_error")
        if self.stopped and browser:
            refused("machine_not_running", next="Call start_machine.")
        if self.stopped and name.startswith("desktop_"):
            self.stopped, woke = False, {"type": "start", "waitedMs": 812}
            if name != "desktop_start":
                refused("desktop_not_running", woke=woke)
        if name == "desktop_start":
            self.up, self.screen = 2, True  # the broker answers on the third call
            self.tabs = self.tabs or [{"id": "t1", "title": "t", "url": "about:blank"}]
            return {"width": 1280, "height": 800} | ({"woke": woke} if woke else {})
        if browser and not self.screen:
            refused("desktop_not_running", next="Call desktop_start.")
        if browser and self.up:
            self.up -= 1
            refused("operation_conflict", message="hostbox-desktop ... ended with 1")
        if name == "browser_navigate":
            self.doc, self.tabs[0]["url"] = self.doc + 1, a["url"]
            self.say("visit")
            return {"url": a["url"], "title": "journey form", "loading": False}
        if name == "browser_snapshot":
            self.shown.append(page := self.page())
            return page
        stale = "ref" in a and a["ref"] not in map(self.ref, range(1, 5))
        if stale:
            refused("operation_conflict", next="Call browser_snapshot, then again.")
        if name == "browser_type":
            setattr(self, "name" if a["ref"] == self.ref(1) else "password", a["text"])
        if name == "browser_click" and a["ref"] == self.ref(3):
            self.say(f"sent {self.name} {self.password}")
        if name == "browser_click" and a["ref"] == self.ref(4) and self.wrong != "tab":
            self.tabs += [{"id": "t2", "url": self.tabs[0]["url"] + "two", "title": ""}]
            self.say("two")
        if name == "browser_tab" and a["action"] == "close":
            self.tabs = [t for t in self.tabs if t["id"] != a["tab"]]
        if name == "browser_tab":
            self.current = a["tab"] if a["action"] == "select" else self.tabs[0]["id"]
            return {"tabs": self.page()["tabs"]}
        if name == "desktop_view":
            return {"url": f"{LINK}#c0de", "expiresAt": "soon"}
        if name in ("write_file", "start_job"):
            self.files[a.get("path", f"{HOME}/port")] = a.get("content", "4242")
        if name == "exec" and cmd.startswith("cat "):
            return {"guestOutput": {"stdout": self.files.get(cmd[4:], "")}}
        self.files.pop(cmd[6:], None) if cmd.startswith("rm -f ") else None
        return {"ok": True, "guestOutput": {"stdout": ""}}


def journey(guest: Guest, capsys, monkeypatch) -> tuple[bool, list[str], list[str]]:
    monkeypatch.setenv("JOURNEY_LOCAL", "1")
    monkeypatch.setattr(browser_journey, "PAUSE", 0)
    monkeypatch.setattr(browser_journey, "fetch", guest.fetch)
    clients = {s: Client(tool=partial(guest.tool, s)) for s in ("own", "two", "all")}
    done = run("jr-web-1", clients, (records := []).append, BrowserJourney)
    return done, capsys.readouterr().out.splitlines(), records


def test_an_agent_reads_the_page_by_ref_acts_on_it_and_wakes_it(capsys, monkeypatch):
    guest = Guest()
    done, lines, records = journey(guest, capsys, monkeypatch)
    assert done and all(line.startswith("ok") for line in lines), lines
    assert tuple(line.split()[2].rstrip(":") for line in lines) == BrowserJourney.STEPS
    said = {line.split()[2]: line for line in lines}
    assert "Call browser_snapshot" in said["stale:"]
    assert "browser_snapshot: machine_not_running, not woken (Call" in said["wake:"]
    assert "start_machine, browser_snapshot: desktop_not_running, not" in said["wake:"]
    assert "desktop_screenshot: desktop_not_running, woke it by start" in said["wake:"]
    assert "answered 200" in said["view:"] and "spent: 401" in said["view:"]
    assert records == ["made machine:m_1", "removed machine:m_1"]
    assert (pw := guest.password) and not any(pw in json.dumps(p) for p in guest.shown)


def test_a_snapshot_that_shows_the_password_fails_and_deletes(capsys, monkeypatch):
    done, lines, records = journey(Guest(leaks=True), capsys, monkeypatch)
    assert not done and lines[4].startswith("FAILED") and "password" in lines[4]
    assert lines[-1].startswith("ok") and records[-1] == "removed machine:m_1"



def test_a_failed_step_never_prints_the_password(capsys, monkeypatch):
    monkeypatch.setattr(BrowserJourney, "WAIT", 0)
    guest = Guest(wrong="tab")
    done, lines, records = journey(guest, capsys, monkeypatch)
    late = next(line for line in lines if line.startswith("FAILED"))
    assert not done and " tab: " in late and "sent" in late, lines
    assert guest.password and guest.password not in "\n".join(lines)
    assert records[-1] == "removed machine:m_1"


def test_only_the_refusals_a_stopped_machine_gives_pass_the_wake(capsys, monkeypatch):
    done, lines, _ = journey(Guest(wrong="wake"), capsys, monkeypatch)
    assert not done and any(x.startswith("FAILED") and " wake: " in x for x in lines)


def test_a_server_error_is_no_proof_the_code_was_spent(capsys, monkeypatch):
    done, lines, _ = journey(Guest(wrong="spent"), capsys, monkeypatch)
    assert not done and any(x.startswith("FAILED") and "503" in x for x in lines)
