"""The browser's broker, run as desktop: `serve CHROMIUM ARGS...` starts Chromium with
its debugging channel on two pipes only it holds, and answers `ask snapshot`, `ask
click REF`, `ask type REF` with the text on stdin, `ask press KEY`, `ask navigate` with
the address on stdin, and `ask tab select|close TAB` on a Unix socket, one at a time.
docs/spec/desktop.md has the rules."""

import fcntl
import json
import os
import re
import select
import socket
import subprocess
import sys
import threading
import time

SOCKET = "/run/hostbox-desktop/browser.sock"
MOST_NODES, MOST_BYTES, MOST_TEXT, SECONDS, STALE = 2000, 256 * 2**10, 500, 20, 4
COVERED, USAGE, MOST_TYPED, LOAD, MOST_URL, MOST_TABS = 5, 2, 4 * 2000, 20, 2048, 20
REFUSED = 6  # Chromium would not open the address
KILLED, CRASHED = 7, 8  # failed after kills for want of memory; the tab's page crashed
ENDED = 9  # Chromium has ended, and the broker with it
RESTORING = 8  # seconds Chromium may list no tab while it opens the ones a stop left
METHODS = {  # To read the tree, scroll, hit-test, click, type, press, open an address,
    # and choose, close, or open a tab. None reads cookies, storage, the network, or
    # runs script in the page.
    "Target.getTargets", "Target.attachToTarget", "Target.detachFromTarget",
    "Target.activateTarget", "Target.closeTarget", "Target.createTarget",
    "Inspector.enable", "Page.enable", "Page.navigate",
    "Page.getFrameTree", "Accessibility.getFullAXTree", "DOM.describeNode",
    "DOM.scrollIntoViewIfNeeded", "DOM.getContentQuads", "DOM.getNodeForLocation",
    "Input.dispatchMouseEvent", "Input.insertText", "Input.dispatchKeyEvent"}
KEYS = {"Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, "Delete": 46,
        "ArrowLeft": 37, "ArrowUp": 38, "ArrowRight": 39, "ArrowDown": 40, "Home": 36,
        "End": 35, "PageUp": 33, "PageDown": 34, "Space": 32}  # fmt: skip
REF, TAB = re.compile("e[0-9]{1,6}"), re.compile("t[0-9]{1,6}")
# At most 2048 characters of an http or https address with a host, or about:blank:
# no file, script, or browser page, and no space or control character.
URL = re.compile(r"(?=.{1,2048}\Z)((?i:https?)://(\[[0-9A-Fa-f:.]+\]|[^\x00-\x20\x7f/?#@:\[\]]+)(:[0-9]{1,5})?"
                 r"([/?#][^\x00-\x20\x7f]*)?|about:blank)")
ACTS = {"button", "link", "textbox", "searchbox", "checkbox", "radio", "combobox",
        "listbox", "option", "menuitem", "menuitemcheckbox", "menuitemradio", "tab",
        "switch", "slider", "spinbutton", "treeitem"}  # fmt: skip
FIELDS = {"textbox", "searchbox", "combobox", "spinbutton", "slider"}
QUIET = {"generic", "none", "GenericContainer", "LineBreak"}
UNSEEN = {"ariaHiddenElement", "ariaHiddenSubtree", "notRendered", "notVisible",
          "inertElement", "inertSubtree"}  # fmt: skip
STATES = ("checked", "selected", "expanded", "disabled", "focused")


class Refused(Exception):
    """Chromium refused a method: for a node, it names nothing on the page now."""


class Crashed(Exception):
    """The tab's page crashed, or its renderer was killed: it answers nothing more."""


class Ended(Exception):
    """Chromium closed its pipe: it has ended, killed or closed, and the broker ends."""


def kills() -> int | None:
    """How many processes the kernel has killed for want of memory: in the machine's
    own cgroup on a container engine, in the guest's kernel in a microVM."""
    for path in ("/sys/fs/cgroup/memory.events", "/proc/vmstat"):
        try:
            with open(path) as counts:
                return int(dict(line.split()[:2] for line in counts)["oom_kill"])
        except (OSError, KeyError, ValueError):
            pass
    return None


def first_to_go(seen: set[str], proc: str = "/proc") -> set[str]:
    """Each new renderer of Chromium's gets oom_score_adj 1000, the most, so the
    kernel short of memory kills a tab, a crash the agent is told of, before the
    browser; no process may lower its own. A zygote's fork is read again until it is
    a renderer. Another user's process takes no write."""
    pids = {pid for pid in os.listdir(proc) if pid.isdigit()}
    for pid in pids - seen:
        try:
            with open(f"{proc}/{pid}/cmdline", "rb") as line:
                said = line.read().rstrip(b"\0").split(b"\0")
            if len(said) == 1:  # A child's title, which Chromium writes as one string.
                said = said[0].split(b" ")
            # Chromium's own switches, before any `--` and the pages after it.
            switches = said[:said.index(b"--")] if b"--" in said else said
            if not said or not os.path.basename(said[0]).startswith(b"chrom"):
                continue
            if b"--type=zygote" in switches:
                pids.discard(pid)
            elif b"--type=renderer" in switches:
                with open(f"{proc}/{pid}/oom_score_adj", "w") as score:
                    score.write("1000")
        except OSError:
            pass
    return pids


def renderers_first() -> None:
    found: set[str] = set()
    while True:
        found = first_to_go(found)
        time.sleep(0.25)


def text(field, most: int = MOST_TEXT) -> str:
    said = re.sub(r"[\s\x00-\x1f\x7f]+", " ", str((field or {}).get("value") or ""))
    return said.strip()[:most]


def quoted(said: str) -> str:
    """A JSON string, so no name or value can read as a ref or end its line."""
    return json.dumps(said, ensure_ascii=False)


def withheld(attrs: dict[str, str]) -> str | None:
    """Why a field's value stays out of a snapshot, or None when it may show."""
    tokens = attrs.get("autocomplete", "").lower().split()
    secret = {"current-password", "new-password", "one-time-code"}
    if attrs.get("type", "").lower() == "password":
        return "password"
    return "secret" if any(t in secret or t.startswith("cc-") for t in tokens) else None


def outline(nodes: list[dict], describe, ref) -> str:
    """The accessibility tree, one node a line. `describe(backend)` is a field's tag
    and attributes, and `ref(backend)` names a node an agent can act on."""
    by, lines, more, size = {node["nodeId"]: node for node in nodes}, [], [], [0]

    def walk(node: dict, depth: int, above: str) -> None:
        props = {p["name"]: (p.get("value") or {}).get("value")
                 for p in node.get("properties", [])}  # fmt: skip
        role, name = text(node.get("role")), text(node.get("name"))
        backend, kids = node.get("backendDOMNodeId"), node.get("childIds", [])
        if props.get("hidden") is True or role == "InlineTextBox" or UNSEEN & {
                r.get("name") for r in node.get("ignoredReasons", [])}:  # fmt: skip
            return
        shown = not (node.get("ignored") or role == "RootWebArea"
                     or (role in QUIET and not name)
                     or (role == "StaticText" and name == above))  # fmt: skip
        if shown and (len(lines) >= MOST_NODES or size[0] > MOST_BYTES - 2**14):
            return more.append(node)
        if shown:
            # A secret field's name, from aria-label, title, or placeholder, may be it,
            # whatever role the page gives it: so any node a name shows is read.
            named = name and role != "StaticText"
            described = backend and (role in ACTS | FIELDS or named)
            tag, attrs = (describe(backend) or ("", {})) if described else ("", {})
            if attrs.get("type", "").lower() == "hidden":
                return
            why = withheld(attrs)
            line = "- " + ("text" if role == "StaticText" else role)
            states = [why] * bool(why)
            line += f" {quoted(name)}" if name and not why else ""
            if role in ACTS and backend and props.get("disabled") is not True:
                line += f" [{ref(backend)}]"
            if role in FIELDS and not why and (value := text(node.get("value"))):
                line += f": {quoted(value)}"
            kids = [] if why or tag in ("INPUT", "TEXTAREA") else kids
            states += [s for s in STATES if props.get(s) not in (None, False, "false")]
            line += f" ({', '.join(states)})" if states else ""
            lines.append("  " * depth + line)
            size[0] += len(json.dumps(lines[-1])) + 1
        for kid in kids:
            if kid in by:
                walk(by[kid], depth + shown, name if shown else above)

    roots = [node for node in nodes if "parentId" not in node]
    walk(roots[0], 0, "") if roots else None
    more and lines.append(f"- (cut at {MOST_NODES} nodes or {MOST_BYTES >> 10} KiB)")
    return "".join(line + "\n" for line in lines)


class Refs:
    """A node keeps its ref across snapshots; one from another document names none.
    Every request acts on the current tab: the one chosen last while it is open, else
    the first page Chromium lists."""

    def __init__(self) -> None:
        self.document, self.given, self.count = None, {}, 0
        self.tabs, self.current = {}, None

    def tab(self, target: str) -> str:
        """A tab's id, which it keeps while it is open."""
        return self.tabs.setdefault(target, f"t{len(self.tabs) + 1}")

    def open(self, cdp: "Chromium", shut=None,
             gone=lambda: False) -> tuple[dict[str, dict], dict]:  # fmt: skip
        """The open tabs by id, and the current one. A tab just closed, `shut`, can be
        listed a moment longer. The wait for a tab ends at once when the asker goes."""
        end = time.monotonic() + RESTORING
        while True:
            targets = cdp.call("Target.getTargets")["targetInfos"]
            tabs = {self.tab(t["targetId"]): t for t in targets
                    if t["type"] == "page" and t["targetId"] != shut}  # fmt: skip
            if tabs:
                break
            if gone() or time.monotonic() >= end:
                raise RuntimeError("Chromium lists no tab")
            time.sleep(0.1)
        mine = [t for t in tabs.values() if t["targetId"] == self.current]
        tab = (mine or [*tabs.values()])[0]
        if not mine and not gone():  # a page in a tab behind another takes no click
            cdp.call("Target.activateTarget", targetId=tab["targetId"])
        self.current = tab["targetId"]
        return tabs, tab

    def name(self, document: str, backend: int) -> str:
        if document != self.document:
            self.document, self.given = document, {}
        if backend not in self.given:
            self.count += 1
            self.given[backend] = f"e{self.count}"
        return self.given[backend]

    def node(self, document: str, ref: str) -> int | None:
        if document == self.document:
            return next((b for b, r in self.given.items() if r == ref), None)


class Chromium:
    def __init__(self, to: int, back: int) -> None:
        self.to, self.back, self.buffer, self.last = to, back, b"", 0
        self.frames = []  # A main frame's new document, or None for its load.
        self.crashed = set()  # The sessions of tabs whose page crashed.

    def read(self, wait: float) -> None:
        if select.select([self.back], [], [], max(wait, 0))[0]:
            data = os.read(self.back, 1 << 20)
            if not data:
                raise Ended("Chromium closed its pipe")
            self.buffer += data

    def heard(self) -> dict | None:
        """The next whole message, noting a document committed or loaded."""
        if b"\0" not in self.buffer:
            return None
        message, self.buffer = self.buffer.split(b"\0", 1)
        said = json.loads(message)
        if said.get("method") == "Inspector.targetCrashed" and said.get("sessionId"):
            self.crashed.add(said.get("sessionId"))
        if said.get("method") in ("Page.frameNavigated", "Page.loadEventFired"):
            frame = said.get("params", {}).get("frame", {})
            if "parentId" not in frame:
                self.frames.append((said.get("sessionId"), frame.get("loaderId")))
        return said

    def send(self, method: str, session: str | None = None, **params) -> int:
        assert method in METHODS, method
        self.last += 1
        sent = {"id": self.last, "method": method, "params": params}
        sent |= {"sessionId": session} if session else {}
        os.write(self.to, json.dumps(sent).encode() + b"\0")  # Short: one write.
        return self.last

    def call(self, method: str, session: str | None = None, **params) -> dict:
        self.send(method, session, **params)
        deadline = time.monotonic() + SECONDS
        while time.monotonic() < deadline:
            while (said := self.heard()) is not None or session in self.crashed:
                if session in self.crashed:
                    raise Crashed(f"the page crashed during {method}")
                if said.get("id") == self.last and "error" in said:
                    raise Refused(said["error"].get("message", ""))
                if said.get("id") == self.last:
                    return said.get("result", {})
            self.read(deadline - time.monotonic())
        raise TimeoutError(f"Chromium did not answer {method}")


def inside(node: dict) -> set[int]:
    kids = [*node.get("children", []), *node.get("shadowRoots", [])]
    return {node.get("backendNodeId"), *(b for kid in kids for b in inside(kid))}


def handle(cdp: Chromium, refs: Refs, asked: dict,
           gone=lambda: False) -> tuple[int, str]:  # fmt: skip
    """`gone()` says the asker has gone, as a takeover's kill leaves it: no mouse event
    starts then. A release follows its press, as a takeover's own release would."""
    if asked == {"do": "idle"}:  # Answered once the request before it has ended.
        return 0, ""
    tabs, tab = refs.open(cdp, gone=gone)
    if asked["do"] == "tab":
        return tabbed(cdp, refs, tabs, asked, gone)
    session = cdp.call("Target.attachToTarget", targetId=tab["targetId"],
                       flatten=True)["sessionId"]  # fmt: skip
    try:
        cdp.call("Inspector.enable", session)  # Says at once that the page crashed.
        if asked["do"] == "navigate":  # A crashed tab's Page.enable never answers.
            return navigate(cdp, session, tab, asked["url"], gone)
        frame = cdp.call("Page.getFrameTree", session)["frameTree"]["frame"]
        document = (tab["targetId"], frame["loaderId"])  # Only this tab's refs hold.
        if asked == {"do": "snapshot"}:
            def describe(backend: int) -> tuple[str, dict[str, str]]:
                try:
                    node = cdp.call("DOM.describeNode", session, backendNodeId=backend)
                except Refused:
                    return "", {"type": "password"}
                words = node["node"].get("attributes", [])
                attrs = dict(zip(words[::2], words[1::2], strict=True))
                return node["node"].get("nodeName", ""), attrs

            nodes = cdp.call("Accessibility.getFullAXTree", session)["nodes"]
            said = outline(nodes, describe, lambda b: refs.name(document, b))
            title = text({"value": tab.get("title")}, MOST_URL)
            page = {"url": tab["url"][:MOST_URL], "title": title, "snapshot": said,
                    "tabs": listed(tabs, tab)}  # fmt: skip
            return 0, json.dumps(page, ensure_ascii=False)
        if asked["do"] == "press":
            return pressed(cdp, session, asked["key"], gone), ""
        backend = refs.node(document, asked["ref"])
        try:
            if backend is None:
                raise Refused("given in no snapshot of this document")
            cdp.call("DOM.scrollIntoViewIfNeeded", session, backendNodeId=backend)
            quads = cdp.call("DOM.getContentQuads", session, backendNodeId=backend)
            quad = quads["quads"][0]
        except (Refused, IndexError):
            return STALE, ""
        x, y = round(sum(quad[0::2]) / 4), round(sum(quad[1::2]) / 4)
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            if kind == "mousePressed":
                hit = cdp.call("DOM.getNodeForLocation", session, x=x, y=y)
                node = cdp.call("DOM.describeNode", session, backendNodeId=backend,
                                depth=-1, pierce=True)["node"]  # fmt: skip
                if hit.get("backendNodeId") not in inside(node):
                    return COVERED, ""
            if kind != "mouseReleased" and gone():
                return 1, ""
            cdp.call("Input.dispatchMouseEvent", session, type=kind, clickCount=1,
                     x=x, y=y, button="none" if kind == "mouseMoved" else "left")
        if asked["do"] == "type":  # Where the click left the focus and the caret.
            if gone():
                return 1, ""
            cdp.call("Input.insertText", session, text=asked["text"])
        return 0, ""
    finally:
        try:
            cdp.call("Target.detachFromTarget", sessionId=session)
        finally:  # and a crash heard while it detached
            cdp.crashed.discard(session)


def listed(tabs: dict[str, dict], tab: dict) -> list[dict]:
    return [{"id": name, "url": t["url"][:512], "current": t is tab,
             "title": text({"value": t.get("title")}, 512)}
            for name, t in [*tabs.items()][:MOST_TABS]]  # fmt: skip


def tabbed(cdp: Chromium, refs: Refs, tabs: dict[str, dict], asked: dict,
           gone) -> tuple[int, str]:  # fmt: skip
    """Chooses or closes a tab, and answers the open tabs. The current tab closed, the
    first page left is current and shown; the last closed, a blank one is opened first,
    so the desktop always has a browser window."""
    if (target := tabs.get(asked["tab"], {}).get("targetId")) is None:
        return STALE, ""
    left = [t["targetId"] for t in tabs.values() if t["targetId"] != target]
    if gone():
        return 1, ""
    if asked["action"] == "close":
        if not left:
            left = [cdp.call("Target.createTarget", url="about:blank")["targetId"]]
        if gone():
            return 1, ""
        cdp.call("Target.closeTarget", targetId=target)
    if asked["action"] == "select" or refs.current == target:
        refs.current = target if asked["action"] == "select" else left[0]
        if gone():  # a takeover during the close: bring no tab forward
            return 1, ""
        cdp.call("Target.activateTarget", targetId=refs.current)
    tabs, tab = refs.open(cdp, target if asked["action"] == "close" else None, gone)
    return 0, json.dumps({"tabs": listed(tabs, tab)}, ensure_ascii=False)


def navigate(cdp: Chromium, session: str, tab: dict, url: str, gone) -> tuple[int, str]:
    """Opens `url` in the tab and waits up to LOAD seconds for its main frame to commit
    that navigation's document and fire its load, or for Chromium to say it failed."""
    if not URL.fullmatch(url):
        return USAGE, ""
    until = time.monotonic() + LOAD
    cdp.call("Page.enable", session)
    if gone():
        return 1, ""
    cdp.frames, sent, went = [], cdp.send("Page.navigate", session, url=url), None
    while True:
        while (said := cdp.heard()) is not None:
            if said.get("id") == sent and "error" in said:
                return REFUSED, ""
            went = said.get("result", {}) if said.get("id") == sent else went
        if session in cdp.crashed:
            raise Crashed("the page crashed during the navigation")
        mine = [loader for on, loader in cdp.frames if on == session]
        loader = (went or {}).get("loaderId")
        done = went is not None and (went.get("errorText") or not loader or (
            loader in mine and None in mine[mine.index(loader):]))  # fmt: skip
        if gone():
            return 1, ""
        if done or time.monotonic() >= until:
            break
        cdp.read(min(0.25, until - time.monotonic()))
    targets = cdp.call("Target.getTargets")["targetInfos"]
    now = next((t for t in targets if t["targetId"] == tab["targetId"]), tab)
    said = {"url": now["url"][:MOST_URL], "loading": not done,
            "title": text({"value": now.get("title")}, MOST_URL)}
    return 0, json.dumps(said, ensure_ascii=False)


def pressed(cdp: Chromium, session: str, name: str, gone) -> int:
    """A named key to the focused element, as Chromium's keyboard sends it: a key that
    types a character says so on its press. Its release follows its press."""
    if gone():
        return 1
    text = {"Enter": "\r", "Space": " "}.get(name, "")
    key, code = " " if name == "Space" else name, KEYS[name]
    for kind in ("keyDown" if text else "rawKeyDown", "keyUp"):
        cdp.call("Input.dispatchKeyEvent", session, type=kind, key=key, code=name,
                 windowsVirtualKeyCode=code, nativeVirtualKeyCode=code,
                 **{"text": text} if text and kind != "keyUp" else {})
    return 0


def answer(cdp, refs: Refs, asked: dict, gone,
           seen: int | None) -> tuple[dict, int | None]:  # fmt: skip
    """One request's answer, its failure's words for hostboxd's log, and the kills
    counted at the last good answer, `seen`: a failure after kills says how many."""
    try:
        code, out, error = *handle(cdp, refs, asked, gone), ""
    except Exception as failed:  # One request's failure ends only that request.
        ended = isinstance(failed, Ended | BrokenPipeError)
        code = ENDED if ended else CRASHED if isinstance(failed, Crashed) else 1
        out, error = "", repr(failed)
    error = error and f"hostbox-browser: {error}"
    now = kills()
    if code == 0 and asked != {"do": "idle"}:
        seen = now
    elif code in (1, CRASHED, ENDED) and None not in (now, seen) and now > seen:
        code, out = code if code == ENDED else KILLED, str(now - seen)
    return {"code": code, "out": out, "error": error}, seen


def gone(conn: socket.socket) -> bool:
    if not select.select([conn], [], [], 0)[0]:
        return False
    try:
        return conn.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


def serve(argv: list[str]) -> None:
    (theirs, to), (back, mine) = os.pipe(), os.pipe()
    # Above 9 and closed on exec, so moving them onto 3 and 4 clobbers neither, and
    # Chromium keeps only those two and its stdio.
    ends = [fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 10) for fd in (theirs, mine)]
    os.close(theirs), os.close(mine)
    chromium = subprocess.Popen(
        [argv[0], "--remote-debugging-pipe", *argv[1:]], stdin=subprocess.DEVNULL,
        close_fds=False, preexec_fn=lambda: (os.dup2(ends[0], 3), os.dup2(ends[1], 4)))
    os.close(ends[0]), os.close(ends[1])
    cdp, refs, listener = Chromium(to, back), Refs(), socket.socket(socket.AF_UNIX)
    os.umask(0o077)
    # Bound and listening under another name first: once the socket is there, a
    # start that waits for it can ask at once.
    os.unlink(f"{SOCKET}.new") if os.path.lexists(f"{SOCKET}.new") else None
    listener.bind(f"{SOCKET}.new")
    os.chmod(f"{SOCKET}.new", 0o600)
    listener.listen(4)
    os.rename(f"{SOCKET}.new", SOCKET)
    seen = kills()
    threading.Thread(target=renderers_first, daemon=True).start()
    while chromium.poll() is None:
        if not select.select([listener], [], [], 0.5)[0]:
            try:
                cdp.read(0)  # Only events arrive between requests: drop them.
            except Ended:
                break
            cdp.buffer = cdp.buffer[cdp.buffer.rfind(b"\0") + 1 :]
            continue
        with listener.accept()[0] as conn:
            conn.settimeout(5)
            try:
                asked = json.loads(conn.makefile("rb").readline(2**16))
                said, seen = answer(cdp, refs, asked, lambda: gone(conn), seen)
            except (OSError, ValueError) as error:
                said = {"code": 1, "out": "", "error": f"hostbox-browser: {error!r}"}
            said["error"] and print(said["error"], file=sys.stderr, flush=True)
            try:
                conn.sendall(json.dumps(said).encode() + b"\n")
            except OSError:
                pass
    sys.exit(f"hostbox-browser: Chromium ended with {chromium.returncode}")


def asking(args: list[str], given: bytes | None) -> dict | None:
    def read(most: int) -> str:  # stdin, or "" when empty, too long, or not UTF-8
        data = sys.stdin.buffer.read(most + 1) if given is None else given
        try:
            return data.decode() if 0 < len(data) <= most else ""
        except UnicodeDecodeError:
            return ""

    match args:
        case ["snapshot" | "idle"]:
            return {"do": args[0]}
        case ["click", ref] if REF.fullmatch(ref):
            return {"do": "click", "ref": ref}
        case ["press", key] if key in KEYS:
            return {"do": "press", "key": key}
        case ["type", ref] if REF.fullmatch(ref) and (typed := read(MOST_TYPED)):
            return {"do": "type", "ref": ref, "text": typed}
        case ["navigate"] if URL.fullmatch(url := read(4 * MOST_URL)):
            return {"do": "navigate", "url": url}
        case ["tab", "select" | "close", tab] if TAB.fullmatch(tab):
            return {"do": "tab", "action": args[1], "tab": tab}


def ask(args: list[str], path: str = SOCKET, given: bytes | None = None) -> int:
    """`given` is what a type writes or a navigate opens, read from stdin when None,
    never shown."""
    if (asked := asking(args, given)) is None:
        print("usage: hostbox-desktop browser snapshot | click eN | type eN <TEXT | "
              "press KEY | navigate <URL | tab select|close tN", file=sys.stderr)
        return USAGE
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(SECONDS + 5)
            conn.connect(path)
            conn.sendall(json.dumps(asked).encode() + b"\n")
            said = json.loads(conn.makefile("rb").readline(8 * MOST_BYTES))
    except (OSError, ValueError) as error:
        # No broker listens, or it ended with no answer: it ends only with Chromium,
        # and a start waits for its socket.
        ended = isinstance(error, FileNotFoundError | ConnectionError) or (
            isinstance(error, json.JSONDecodeError) and not error.doc)  # fmt: skip
        if args == ["idle"] and (ended or isinstance(error, ConnectionError)):
            return 0  # No broker: none of its requests is in flight.
        print(f"hostbox-desktop: the browser's broker does not answer: {error!r}",
              file=sys.stderr)  # fmt: skip
        return ENDED if ended else 1
    if said.get("error"):  # to hostboxd, which logs it
        print(said["error"], file=sys.stderr)
    sys.stdout.buffer.write(said["out"].encode(errors="replace"))  # A lone surrogate.
    return said["code"]


if __name__ == "__main__":
    if sys.argv[1:2] == ["serve"] and sys.argv[2:]:
        serve(sys.argv[2:])
    sys.exit(ask(sys.argv[2:]) if sys.argv[1:2] == ["ask"] else 2)
