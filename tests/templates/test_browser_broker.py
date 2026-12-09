import importlib.util
import json
import sys
from pathlib import Path
from types import SimpleNamespace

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
    page = SimpleNamespace(call=lambda m, _=None, **p: called.append(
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
