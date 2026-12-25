import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from test_browser_broker import PATH, broker

STAND_IN = r"""
import json, os, sys, time
assert sys.argv[1] == "--remote-debugging-pipe", sys.argv
assert sorted(map(int, os.listdir("/dev/fd")))[:-1] == [0, 1, 2, 3, 4]
buffer, log, on, made = b"", open(sys.argv[2], "a"), "T", 0
tabs, loader = {"T": ("u", "T"), "V": ("v", "V")}, {"T": "L1", "V": "L1"}
def say(said): os.write(4, json.dumps(said).encode() + b"\0")
def held(method):  # The test holds Chromium on a method, the scroll by default.
    try:
        return method == (open(log.name + "h").read() or "DOM.scrollIntoViewIfNeeded")
    except FileNotFoundError:
        return False
tree = [{"nodeId": "1", "role": {"value": "RootWebArea"}, "childIds": ["2"]},
        {"nodeId": "2", "parentId": "1", "role": {"value": "button"},
         "name": {"value": "Go"}, "backendDOMNodeId": 3}]
while chunk := os.read(3, 65536):
    buffer += chunk
    while b"\0" in buffer:
        line, buffer = buffer.split(b"\0", 1)
        asked = json.loads(line)
        if os.path.exists(log.name + "x"):  # the test kills the browser
            os._exit(9)
        method, params = asked["method"], asked["params"]
        print(method, json.dumps(params), file=log, flush=True)
        while held(method):
            time.sleep(0.01)  # Chromium is slow to answer while the test holds it.
        on = params["targetId"] if method == "Target.attachToTarget" else on
        if method == "Target.createTarget":
            made += 1
            tabs[f"N{made}"], loader[f"N{made}"] = (params["url"], ""), "L1"
        tabs.pop(params["targetId"]) if method == "Target.closeTarget" else None
        listed = [{"type": "page", "targetId": t, "url": u, "title": n}
                  for t, (u, n) in tabs.items()]
        result = {"Target.getTargets": {"targetInfos": listed},
                  "Target.attachToTarget": {"sessionId": "S"},
                  "Target.createTarget": {"targetId": f"N{made}"},
                  "Page.getFrameTree": {
                      "frameTree": {"frame": {"loaderId": loader[on]}}},
                  "Accessibility.getFullAXTree": {"nodes": tree},
                  "DOM.getContentQuads": {"quads": [[10, 10, 30, 10, 30, 20, 10, 20]]},
                  "DOM.getNodeForLocation": {"backendNodeId": 3},
                  "DOM.describeNode": {"node": {"backendNodeId": 3}},
                  }.get(method, {})
        if params.get("type") == "mouseReleased":
            loader[on] = "L2"
        if method == "Page.navigate":  # An older load first: not this navigation's.
            result = {"frameId": "F", "loaderId": "L3"}
            say({"method": "Page.loadEventFired", "sessionId": "S", "params": {}})
        say({"method": "Target.event"})
        if method == "Page.navigate" and "refused" in params["url"]:
            say({"id": asked["id"], "error": {"code": -32000, "message": "invalid"}})
            continue
        say({"id": asked["id"], "result": result})
        if method == "Page.navigate" and "slow" not in params["url"]:
            tabs[on] = (params["url"], "A")
            frame = {"id": "F", "loaderId": "L3", "url": params["url"]}
            say({"method": "Page.frameNavigated", "sessionId": "S",
                 "params": {"frame": frame}})
            say({"method": "Page.loadEventFired", "sessionId": "S", "params": {}})
"""


def test_the_broker_holds_the_pipes_and_answers_snapshot_and_click(capsys):
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        sock, log, chromium = f"{folder}/b.sock", f"{folder}/log", f"{folder}/chromium"
        Path(chromium).write_text(f"#!{sys.executable}\n{STAND_IN}")
        os.chmod(chromium, 0o755)
        code = (f"import sys; sys.path[0] = {str(PATH.parent)!r}; import browser; "
                f"browser.SOCKET = {sock!r}; browser.serve([{chromium!r}, {log!r}])")
        serve = subprocess.Popen([sys.executable, "-B", "-c", code])  # no __pycache__
        try:
            started(sock, serve)
            assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
            assert broker.ask(["snapshot"], sock) == 0
            said = json.loads(capsys.readouterr().out)
            assert said == {
                "url": "u", "title": "T", "snapshot": '- button "Go" [e1]\n', "tabs": [
                    {"id": "t1", "url": "u", "title": "T", "current": True},
                    {"id": "t2", "url": "v", "title": "V", "current": False}]}
            assert broker.ask(["click", "e1"], sock) == 0
            assert broker.ask(["click", "e1"], sock) == broker.STALE
            assert broker.ask(["click", "e9"], sock) == broker.STALE
            assert broker.ask(["click", "1"], sock) == broker.ask(["type"], sock) == 2
            assert broker.ask(["snapshot"], sock) == 0
            assert "[e2]" in capsys.readouterr().out
            Path(f"{log}h").touch()
            with socket.socket(socket.AF_UNIX) as asker:  # killed mid-click
                asker.connect(sock), asker.sendall(b'{"do": "click", "ref": "e2"}\n')
                while "scrollIntoView" not in Path(log).read_text().splitlines()[-1]:
                    time.sleep(0.01)
            Path(f"{log}h").unlink()
            assert broker.ask(["idle"], sock) == 0  # after the click has ended
            assert broker.ask(["idle"], f"{folder}/none.sock") == 0
        finally:
            serve.terminate(), serve.wait(5)
        called = [line.split(" ", 1) for line in Path(log).read_text().splitlines()]
    assert {method for method, _ in called} <= broker.METHODS
    pressed = [json.loads(p) for m, p in called if m == "Input.dispatchMouseEvent"]
    assert [(p["type"], p["x"], p["y"]) for p in pressed] == [
        ("mouseMoved", 20, 15), ("mousePressed", 20, 15), ("mouseReleased", 20, 15)]


def started(sock: str, serve: subprocess.Popen) -> None:
    """Until the broker listens, which its socket being there says. The bound only
    ends a broker that hangs: one slow to start on a busy computer is waited for."""
    ends = time.monotonic() + 60
    while not os.path.exists(sock):
        assert serve.poll() is None, f"the broker ended with {serve.returncode}"
        assert time.monotonic() < ends, "the broker never listened"
        time.sleep(0.01)


@contextmanager
def served(setup: str = "pass"):
    """The broker on a stand-in Chromium: its socket, and the methods it was sent."""
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        sock, log, chromium = f"{folder}/b.sock", f"{folder}/log", f"{folder}/chromium"
        Path(chromium).write_text(f"#!{sys.executable}\n{STAND_IN}")
        os.chmod(chromium, 0o755)
        code = (f"import sys; sys.path[0] = {str(PATH.parent)!r}; import browser; "
                f"browser.SOCKET = {sock!r}; {setup}; "
                f"browser.serve([{chromium!r}, {log!r}])")
        serve, called = subprocess.Popen([sys.executable, "-B", "-c", code]), []
        try:
            started(sock, serve)
            yield sock, log, called
        finally:
            serve.terminate(), serve.wait(5)
            lines = Path(log).read_text().splitlines()
            called += [(m, json.loads(p)) for m, p in (x.split(" ", 1) for x in lines)]
    assert {method for method, _ in called} <= broker.METHODS


def test_the_broker_types_into_a_ref_presses_a_key_and_stops_at_a_takeover(capsys):
    with served() as (sock, log, called):
        assert broker.ask(["snapshot"], sock) == 0
        assert broker.ask(["type", "e1"], sock, "hunter2 ü".encode()) == 0
        assert broker.ask(["press", "Enter"], sock) == 0
        assert broker.ask(["type", "e1"], sock, b"x") == broker.STALE  # a new page
        assert broker.ask(["press", "F13"], sock) == 2
        assert broker.ask(["type", "e1"], sock, b"") == 2
        assert broker.ask(["snapshot"], sock) == 0
        Path(f"{log}h").touch()
        with socket.socket(socket.AF_UNIX) as asker:  # killed mid-type
            asker.connect(sock)
            asker.sendall(b'{"do": "type", "ref": "e2", "text": "late"}\n')
            while "scrollIntoView" not in Path(log).read_text().splitlines()[-1]:
                time.sleep(0.01)
        Path(f"{log}h").unlink()
        assert broker.ask(["idle"], sock) == 0
    assert "hunter2" not in "".join(capsys.readouterr())
    sent = [(m, p.get("type"), p.get("text")) for m, p in called if "Input." in m]
    assert sent == [
        ("Input.dispatchMouseEvent", "mouseMoved", None),
        ("Input.dispatchMouseEvent", "mousePressed", None),
        ("Input.dispatchMouseEvent", "mouseReleased", None),
        ("Input.insertText", None, "hunter2 ü"),
        ("Input.dispatchKeyEvent", "keyDown", "\r"),
        ("Input.dispatchKeyEvent", "keyUp", None)]


def test_the_broker_navigates_and_waits_for_that_navigation_s_load(capsys):
    def asked(*args: str, url: bytes | None = None) -> tuple[int, dict | str]:
        code, out = broker.ask(list(args), sock, url), capsys.readouterr().out
        return code, json.loads(out) if out else out

    with served("browser.LOAD = 3") as (sock, log, called):
        page = {"url": "https://a.test/x?q=1", "title": "A", "loading": False}
        assert asked("navigate", url=b"https://a.test/x?q=1") == (0, page)
        for no in (b"file:///etc/passwd", b"javascript:alert(1)", b"data:text/html,x",
                   b"chrome://settings", b"about:config", b"https:///etc", b"",
                   b"view-source:https://a.test", b"https://" + b"a" * 2048,
                   b"http://a b", b"http://a.test/\xff", b"http://@", b"https://:443/",
                   b"http://u:p@a.test/", b"http://a.test:99999999/"):
            assert asked("navigate", url=no) == (2, ""), no
        assert asked("navigate", url=b"https://refused.test/") == (6, "")
        assert asked("navigate", url=b"about:blank")[1]["title"] == "A"
        began = time.monotonic()
        code, said = asked("navigate", url=b"https://slow.test/")
        assert (code, said["loading"], round(time.monotonic() - began)) == (0, True, 3)
        assert asked("snapshot")[1]["tabs"][0] == {
            "id": "t1", "url": "about:blank", "title": "A", "current": True}
        with socket.socket(socket.AF_UNIX) as asker:  # killed mid-load
            asker.connect(sock), asker.sendall(
                b'{"do": "navigate", "url": "https://slow.test/"}\n')
            while "Page.navigate" not in Path(log).read_text().splitlines()[-1]:
                time.sleep(0.01)
        began = time.monotonic()
        assert asked("idle") == (0, "") and time.monotonic() - began < 1.5
    went = [p["url"] for m, p in called if m == "Page.navigate"]
    assert went == ["https://a.test/x?q=1", "https://refused.test/", "about:blank"] + [
        "https://slow.test/"] * 2


def test_the_broker_keeps_a_current_tab_that_select_and_close_change(capsys):
    def asked(*args: str) -> tuple[int, dict | str]:
        code, out = broker.ask(list(args), sock), capsys.readouterr().out
        return code, json.loads(out) if out else out

    def tab(id: str, url: str, title: str, current: bool = True) -> dict:
        return {"id": id, "url": url, "title": title, "current": current}

    with served() as (sock, log, called):
        assert asked("snapshot")[1]["snapshot"] == '- button "Go" [e1]\n'
        assert asked("tab", "select", "t2") == (0, {"tabs": [
            tab("t1", "u", "T", False), tab("t2", "v", "V")]})
        page = asked("snapshot")[1]
        assert (page["url"], page["title"], page["snapshot"]) == (
            "v", "V", '- button "Go" [e2]\n')
        assert asked("click", "e1")[0] == broker.STALE  # a ref from the other tab
        assert asked("click", "e2")[0] == 0
        assert asked("tab", "select", "t9")[0] == broker.STALE
        for no in (["tab", "select", "x"], ["tab", "open", "t1"], ["tab", "close"]):
            assert asked(*no) == (2, "")
        assert asked("tab", "close", "t2") == (0, {"tabs": [tab("t1", "u", "T")]})
        assert asked("snapshot")[1]["url"] == "u"
        assert asked("tab", "close", "t1") == (0, {"tabs": [
            tab("t3", "about:blank", "")]})  # the last tab leaves a blank one open
        Path(f"{log}h").write_text("Target.getTargets")
        before = len(Path(log).read_text().splitlines())
        with socket.socket(socket.AF_UNIX) as asker:  # killed mid-close
            asker.connect(sock)
            asker.sendall(b'{"do": "tab", "action": "close", "tab": "t3"}\n')
            while "getTargets" not in "".join(
                    Path(log).read_text().splitlines()[before:]):  # this close's
                time.sleep(0.01)
        Path(f"{log}h").unlink()
        assert asked("idle") == (0, "")
        assert asked("snapshot")[1]["tabs"] == [tab("t3", "about:blank", "")]
    changed = [(m, p.get("targetId", p.get("url"))) for m, p in called
               if m in ("Target.activateTarget", "Target.closeTarget",
                        "Target.createTarget")]  # fmt: skip
    assert changed == [  # the first: the tab the broker chose, shown
        ("Target.activateTarget", "T"),
        ("Target.activateTarget", "V"), ("Target.closeTarget", "V"),
        ("Target.activateTarget", "T"), ("Target.createTarget", "about:blank"),
        ("Target.closeTarget", "T"), ("Target.activateTarget", "N1")]
    attached = [p["targetId"] for m, p in called if m == "Target.attachToTarget"]
    assert attached == ["T", "V", "V", "V", "T", "N1"]


def test_a_browser_that_ended_is_said_so_and_how_many_kills_came_before(capsys):
    """Chromium killed mid-request, or before it: the request answers ENDED, with the
    kills since the last good answer, and so does every request after."""
    counts = "browser.kills = lambda c=iter([1, 1, 3]): next(c, 3)"
    with served(counts) as (sock, log, _):
        assert broker.ask(["snapshot"], sock) == 0
        capsys.readouterr()
        Path(f"{log}x").touch()
        assert broker.ask(["snapshot"], sock) == broker.ENDED
        assert capsys.readouterr().out == "2"
        for _ in range(50):
            if broker.ask(["snapshot"], sock) == broker.ENDED and not capsys.readouterr(
                    ).out:  # fmt: skip
                break
            time.sleep(0.05)
        else:
            raise AssertionError("a request after the browser ended was not ENDED")
        assert broker.ask(["idle"], sock) == 0  # no request of its is in flight
        assert broker.ask(["snapshot"], f"{sock}.none") == broker.ENDED
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:  # it ends mid-request
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(f"{folder}/b.sock"), server.listen(1)
            asker = subprocess.Popen([sys.executable, "-B", "-c", (
                f"import sys; sys.path[0] = {str(PATH.parent)!r}; import browser; "
                f"sys.exit(browser.ask(['snapshot'], {folder + '/b.sock'!r}))")])
            server.settimeout(60)  # the asker's start, however busy the computer
            server.accept()[0].close()
            assert asker.wait(60) == broker.ENDED
