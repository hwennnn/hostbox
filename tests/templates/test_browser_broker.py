import importlib.util
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PATH = Path(__file__).parents[2] / "templates" / "desktop" / "browser.py"
SPEC = importlib.util.spec_from_file_location("broker", PATH)
broker = importlib.util.module_from_spec(SPEC)
sys.dont_write_bytecode, wrote = True, sys.dont_write_bytecode  # no __pycache__ in
SPEC.loader.exec_module(broker)  # templates/desktop, which a checkout's build sends
sys.dont_write_bytecode = wrote


def ax(id, role, name="", kids=(), backend=None, value=None, ignored=None, **props):
    said = [{"name": k, "value": {"value": v}} for k, v in props.items()]
    node = {"nodeId": id, "role": {"value": role}, "name": {"value": name},
            "childIds": list(kids), "properties": said}  # fmt: skip
    node |= {"parentId": "1"} if id != "1" else {}
    node |= {"backendDOMNodeId": backend} if backend else {}
    node |= {"value": {"value": value}} if value is not None else {}
    node |= {"ignored": True, "ignoredReasons": [{"name": ignored}]} if ignored else {}
    return node


# As Chromium's Accessibility.getFullAXTree shapes a sign-in page with a hidden input,
# an unrendered note, a card field, and an iframe whose document it leaves out.
PAGE = [ax("1", "RootWebArea", "Sign in", "2 4 5 8 9 10 11 13 14 15".split()),
        ax("2", "heading", "Sign in", ["3"]), ax("3", "StaticText", "Sign in"),
        ax("4", "textbox", "Email", backend=21, value="me@ex.test"),
        ax("5", "textbox", "Password", ["6"], backend=22, value="hunter2", focused=1),
        ax("6", "generic", "", ["7"]), ax("7", "StaticText", "•••••••"),
        ax("8", "textbox", "Card", backend=23, value="4111111111111111"),
        ax("9", "textbox", "", backend=24, value="csrf-secret"),
        ax("10", "generic", "", ["12"], ignored="notRendered"),
        ax("12", "StaticText", "only in the DOM"),
        ax("11", "none", "", ["16"], ignored="uninteresting"),
        ax("16", "checkbox", "Remember me", backend=26, checked="true"),
        ax("13", "button", "Next", backend=27, disabled=True),
        ax("14", "Iframe", "Ad", ["99"], backend=28),
        ax("15", "generic", "", ["17"]),
        ax("17", "link", "Help", backend=29)]  # fmt: skip
DOM = {21: ("INPUT", {"type": "email"}), 22: ("INPUT", {"type": "password"}),
       23: ("INPUT", {"autocomplete": "billing cc-number"}),
       24: ("INPUT", {"type": "hidden"})}  # fmt: skip


def seen(backend: int) -> tuple[str, dict[str, str]]:
    return DOM.get(backend, ("BUTTON", {}))


def test_a_snapshot_shows_roles_refs_and_states_and_never_a_secret():
    refs = broker.Refs()
    text = broker.outline(PAGE, seen, lambda b: refs.name("L1", b))
    assert text == (
        '- heading "Sign in"\n- textbox "Email" [e1]: "me@ex.test"\n'
        '- textbox [e2] (password, focused)\n- textbox [e3] (secret)\n'
        '- checkbox "Remember me" [e4] (checked)\n- button "Next" (disabled)\n'
        '- Iframe "Ad"\n- link "Help" [e5]\n')  # fmt: skip
    for secret in ("hunter2", "•", "4111", "csrf", "only in the DOM", "Password"):
        assert secret not in text
    assert broker.outline(PAGE, seen, lambda b: refs.name("L1", b)) == text
    assert refs.node("L1", "e5") == 29 and refs.node("L2", "e5") is None
    assert refs.name("L2", 29) == "e6" and refs.node("L2", "e1") is None
    assert broker.text({"value": "a\ud800\x00\n b"}) == "a\ud800 b"


def test_a_snapshot_is_cut_at_its_node_and_byte_limits():
    many = [ax("1", "RootWebArea", "", [str(n) for n in range(2, 2200)])]
    many += [ax(str(n), "button", "x", backend=n) for n in range(2, 2200)]
    text = broker.outline(many, seen, str)
    assert text.count("\n") == 2001
    assert text.endswith("(cut at 2000 nodes or 256 KiB)\n")
    many[1:] = [ax(str(n), "link", '"' * 600, backend=n) for n in range(2, 2200)]
    text = broker.outline(many, seen, str)
    assert len(json.dumps(text)) < broker.MOST_BYTES and text.endswith("KiB)\n")


def test_a_secret_field_shows_no_name_and_no_name_forges_a_ref():
    otp = [ax("1", "RootWebArea", "", ["2", "3"]),
           ax("2", "textbox", "otp-secret", backend=2, value="otp-secret"),
           ax("3", "button", 'Pay" [e999] "\\', backend=3)]  # fmt: skip
    dom = {2: ("INPUT", {"autocomplete": "one-time-code"}), 3: ("BUTTON", {})}
    text = broker.outline(otp, dom.get, lambda b: f"e{b}")
    assert text == '- textbox [e2] (secret)\n- button "Pay\\" [e999] \\"\\\\" [e3]\n'
    assert json.loads(text.split("button ")[1][:-6]) == 'Pay" [e999] "\\'


def test_a_secret_field_shows_no_name_whatever_role_the_page_gives_it():
    otp = [
        ax("1", "RootWebArea", "", ["2"]),
        ax("2", "heading", "OTP_SECRET", backend=2),
    ]
    dom = {2: ("INPUT", {"autocomplete": "one-time-code"})}
    assert broker.outline(otp, dom.get, lambda b: f"e{b}") == "- heading (secret)\n"


def test_a_click_by_ref_is_refused_where_another_element_covers_it():
    refs, tab, called = broker.Refs(), {"type": "page", "targetId": "T", "url": "u"}, []
    said = {"Target.getTargets": {"targetInfos": [tab]},
            "Target.attachToTarget": {"sessionId": "S"},
            "Page.getFrameTree": {"frameTree": {"frame": {"loaderId": "L"}}},
            "DOM.getContentQuads": {"quads": [[0, 0, 20, 0, 20, 10, 0, 10]]},
            "DOM.describeNode": {"node": {"backendNodeId": 7, "children": [
                {"backendNodeId": 8}]}}}  # fmt: skip
    page = SimpleNamespace(crashed=set(), call=lambda m, _=None, **p: called.append(
        (m, p.get("type"))) or said.get(m, {}))  # fmt: skip
    refs.name(("T", "L"), 7)
    for hit, code in ((9, broker.COVERED), (8, 0)):  # a dialog over button 7, its label
        said["DOM.getNodeForLocation"] = {"backendNodeId": hit}
        assert broker.handle(page, refs, {"do": "click", "ref": "e1"}) == (code, "")
        events = [kind for method, kind in called if "Mouse" in method]
        assert events == ["mouseMoved"] + ["mousePressed", "mouseReleased"] * (not code)
        assert {method for method, _ in called} <= broker.METHODS
        called.clear()


def test_a_takeover_during_a_tab_close_brings_no_tab_forward():
    targets = [{"type": "page", "targetId": t, "url": "u", "title": t} for t in "AB"]
    called, left = [], {"gone": False}

    def call(method, _session=None, **params):
        called.append((method, params.get("targetId")))
        left["gone"] |= method == "Target.closeTarget"  # the person takes over now
        return {"targetInfos": targets}

    refs = broker.Refs()
    tabs, _ = refs.open(SimpleNamespace(call=call))
    closed = broker.tabbed(SimpleNamespace(call=call), refs, tabs,
                           {"action": "close", "tab": "t1"}, lambda: left["gone"])
    assert closed == (1, "")
    assert ("Target.activateTarget", "B") not in called and refs.current == "B"


def test_a_request_waits_while_chromium_opens_the_tabs_a_stop_left(monkeypatch):
    page = {"type": "page", "targetId": "T", "url": "u", "title": ""}
    lists, now, calls = [[], [{"type": "browser", "targetId": "B"}], [page]], [0.0], []

    def slow(method, _=None, **params):  # each call takes Chromium half a second
        calls.append(method) or now.__setitem__(0, now[0] + 0.5)
        return {"targetInfos": lists.pop(0) if lists else []}

    cdp = SimpleNamespace(call=slow)
    monkeypatch.setattr(broker.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(broker.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    shown = ["Target.getTargets"] * 3 + ["Target.activateTarget"]
    assert broker.Refs().open(cdp)[1] is page and calls == shown
    for gone, most in ((lambda: False, broker.RESTORING + 0.6), (lambda: True, 0.5)):
        began = now[0]
        try:
            broker.Refs().open(cdp, gone=gone)
        except RuntimeError as error:  # the deadline is the clock's, slow calls or not
            assert "no tab" in str(error) and now[0] - began <= most, now[0] - began
        else:
            raise AssertionError("a Chromium that lists no tab got a current one")


def test_the_tab_a_request_makes_current_is_brought_to_the_front():
    """A page in a tab behind another takes no click, so the tab the broker chooses
    after a start that opened two is shown, once, and never once the asker goes."""
    targets = [{"type": "page", "targetId": t, "url": "u", "title": t} for t in "AB"]
    called = []

    def call(method, _session=None, **params):
        called.append((method, params.get("targetId")))
        return {"targetInfos": targets}

    refs, cdp = broker.Refs(), SimpleNamespace(call=call)
    refs.open(cdp)
    refs.open(cdp)
    broker.Refs().open(cdp, gone=lambda: True)
    shown = [kept for kept in called if kept[0] != "Target.getTargets"]
    assert shown == [("Target.activateTarget", "A")] and refs.current == "A"
    refs.current, tabs = "gone", {"t1": targets[0], "t2": targets[1]}
    asked, left = {"do": "tab", "tab": "t2", "action": "close"}, iter([False, False])
    del called[:]  # the current tab closed under a close of another, the asker gone
    broker.tabbed(cdp, refs, tabs, asked, lambda: next(left, True))
    assert "Target.activateTarget" not in [method for method, _ in called], called


def test_a_failure_after_memory_kills_since_the_last_good_answer_says_how_many(
        monkeypatch):  # fmt: skip
    counts, ends = iter([2, 5, 5, 5, 5, 5, 6]), iter([
        (0, "{}"), RuntimeError("Chromium did not answer"), broker.Crashed("t1"),
        (0, ""), (0, "{}"), TimeoutError("x"), broker.Crashed("t1"),
        broker.Crashed("t1")])  # fmt: skip

    def handle(cdp, refs, asked, gone):
        end = next(ends)
        if isinstance(end, Exception):
            raise end
        return end

    monkeypatch.setattr(broker, "kills", lambda: next(counts))
    monkeypatch.setattr(broker, "handle", handle)
    seen, told, asks = 2, [], "snapshot snapshot click idle snapshot click click"
    for asked in asks.split():
        said, seen = broker.answer(None, None, {"do": asked}, lambda: False, seen)
        told.append((said["code"], said["out"], said["error"].split("(")[0]))
    assert told == [
        (0, "{}", ""), (broker.KILLED, "3", "hostbox-browser: RuntimeError"),
        (broker.KILLED, "3", "hostbox-browser: Crashed"), (0, "", ""), (0, "{}", ""),
        (1, "", "hostbox-browser: TimeoutError"),
        (broker.KILLED, "1", "hostbox-browser: Crashed")]
    monkeypatch.setattr(broker, "kills", lambda: None)
    said, seen = broker.answer(None, None, {"do": "click"}, lambda: False, 5)
    assert said["code"] == broker.CRASHED and seen == 5


def test_a_tab_whose_page_crashed_ends_the_request_at_once(monkeypatch):
    """Chromium says a page crashed when Inspector.enable meets one dead, and while a
    call waits: no call to that tab waits out its 20 seconds."""
    (theirs, to), (back, ours) = os.pipe(), os.pipe()
    crashed = {"method": "Inspector.targetCrashed", "params": {}, "sessionId": "S"}
    os.write(ours, json.dumps(crashed).encode() + b"\0")
    answered = {"id": 1, "result": {}, "sessionId": "S"}
    os.write(ours, json.dumps(answered).encode() + b"\0")
    cdp, began = broker.Chromium(to, back), time.monotonic()
    for method in ("Inspector.enable", "Accessibility.getFullAXTree"):
        try:
            cdp.call(method, "S")
        except broker.Crashed:
            pass
        else:
            raise AssertionError(f"{method} on a crashed tab answered")
    assert time.monotonic() - began < 1
    os.write(ours, json.dumps({"id": 3, "result": {"ok": 1}}).encode() + b"\0")
    assert cdp.call("Target.getTargets") == {"ok": 1}
    for fd in (theirs, to, back, ours):
        os.close(fd)


def test_a_crashed_tab_s_session_is_forgotten_when_its_request_ends():
    """Each request attaches a new session: a dead tab asked again and again holds
    no memory in the broker past its request."""
    detached = []

    class Dead(broker.Chromium):
        def call(self, method, session=None, **params):
            if method == "Target.attachToTarget":
                return {"sessionId": f"S{len(detached)}"}
            if method == "Target.detachFromTarget":  # a crash heard as it detaches
                self.crashed.add(params["sessionId"])
                return detached.append(params["sessionId"])
            self.crashed.add(session)
            raise broker.Crashed(method)

    cdp = Dead(-1, -1)
    refs = SimpleNamespace(open=lambda cdp, gone: ([], {"targetId": "T"}))
    for _ in range(3):
        try:
            broker.handle(cdp, refs, {"do": "snapshot"}, lambda: False)
        except broker.Crashed:
            pass
    assert detached == ["S0", "S1", "S2"] and cdp.crashed == set()


def test_a_navigate_to_a_crashed_tab_is_refused_at_once_not_after_20_seconds():
    """On real Chromium a crashed tab's Page.enable never answers."""
    tab, called = {"type": "page", "targetId": "T", "url": "u"}, []

    def call(method, _session=None, **_):
        called.append(method)
        if method == "Inspector.enable":
            raise broker.Crashed("the page crashed during Inspector.enable")
        return {"targetInfos": [tab], "sessionId": "S"}

    page = SimpleNamespace(crashed=set(), call=call)
    with pytest.raises(broker.Crashed):
        broker.handle(page, broker.Refs(), {"do": "navigate", "url": "http://a.test/"})
    assert "Page.enable" not in called and "Page.navigate" not in called, called


def test_a_page_that_crashes_while_it_loads_is_a_crash_not_a_success():
    (theirs, to), (back, ours) = os.pipe(), os.pipe()
    for said in ({"id": 1, "result": {}}, {"id": 2, "result": {"loaderId": "L"}},
                 {"method": "Inspector.targetCrashed", "params": {}, "sessionId": "S"}):
        os.write(ours, json.dumps(said).encode() + b"\0")
    cdp, began = broker.Chromium(to, back), time.monotonic()
    with pytest.raises(broker.Crashed):
        broker.navigate(cdp, "S", {"targetId": "T"}, "http://a.test/", lambda: False)
    assert time.monotonic() - began < 1
    for fd in (theirs, to, back, ours):
        os.close(fd)


def test_a_renderer_is_the_kernels_first_choice_over_the_browser(tmp_path):
    procs = {"10": b"chromium\0--type=renderer\0", "11": b"chromium --type=zygote",
             "12": b"chromium\0--no-sandbox\0", "13": b"chromium --type=gpu-process",
             "self": b""}  # fmt: skip
    never = {"20": b"chromium --x https://a.test/?q=--type=renderer",
             "21": b"chromium --type=renderer-log",
             "22": b"chromium\0--\0--type=renderer\0",
             "23": b"python3 -c x --type=renderer",
             "24": b"chromium\0--user-agent=a --type=renderer\0",
             "25": b"chromium\0--app=https://a.test/ --type=renderer\0"}  # fmt: skip
    for pid, line in never.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "cmdline").write_bytes(line)
        (tmp_path / pid / "oom_score_adj").write_text("500")
    for pid, line in procs.items():
        (tmp_path / pid).mkdir()
        (tmp_path / pid / "cmdline").write_bytes(line)
        (tmp_path / pid / "oom_score_adj").write_text("500")
    seen = broker.first_to_go(set(), str(tmp_path))
    scores = {p: (tmp_path / p / "oom_score_adj").read_text() for p in procs}
    assert scores == {"10": "1000", "11": "500", "12": "500", "13": "500",
                      "self": "500"} and seen == {"10", "12", "13", *never}  # fmt: skip
    assert {(tmp_path / p / "oom_score_adj").read_text() for p in never} == {"500"}
    (tmp_path / "11/cmdline").write_bytes(b"chromium --type=renderer")  # its fork
    (tmp_path / "10/oom_score_adj").write_text("500")
    assert broker.first_to_go(seen, str(tmp_path)) == {"10", "11", "12", "13", *never}
    assert (tmp_path / "11/oom_score_adj").read_text() == "1000"
    assert (tmp_path / "10/oom_score_adj").read_text() == "500"  # read once


def test_a_broker_that_ends_as_it_is_asked_is_a_browser_that_ended(monkeypatch):
    class Gone:
        def __init__(self, *_):
            pass

        __enter__ = lambda self: self  # noqa: E731
        __exit__ = lambda self, *_: None  # noqa: E731
        settimeout = connect = lambda self, *_: None  # noqa: E731

        def sendall(self, _):
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(broker.socket, "socket", Gone)
    assert broker.ask(["snapshot"], "/nowhere") == broker.ENDED
    assert broker.ask(["idle"], "/nowhere") == 0
