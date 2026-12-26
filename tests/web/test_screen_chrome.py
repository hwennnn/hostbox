"""The viewer in a real headless Chrome, against the fake runtime's VNC server.

HOSTBOX_SHOTS=DIR saves what the page looked like in each state, in the dark
and the light theme."""

import asyncio
import base64
import json
import os
import socket
import statistics
import threading
import time
from datetime import timedelta
from pathlib import Path

from test_pool_script import chrome, page, pytestmark, signed_in, until  # noqa: F401

from hostbox.desktop import control
from hostbox.runtime.base import INPUT
from hostbox.runtime.fake import PAINTED, PRESSED, _finished

SAID = "document.getElementById('said').textContent"
WHY = "document.getElementById('why')"
BODY = f"{WHY}.firstChild?.textContent"
CODE = "document.querySelector('#why code')?.textContent"
SIZE = "document.getElementById('size')"
CANVAS = "document.getElementById('screen')"
PIXEL = f"[...{CANVAS}.getContext('2d').getImageData(9, 9, 1, 1).data]"
STALE = "document.querySelector('.view').classList.contains('stale')"
SEEN = f"getComputedStyle({CANVAS}).opacity"
AGAIN = "This page connects when it starts."
LINE = "document.getElementById('holds')"
HOLDS = f"{LINE}.textContent"
ROW = f"{LINE}.parentElement"
PANEL = "getComputedStyle(document.querySelector('.line')).backgroundColor"
TAKE = "document.getElementById('take')"
BACK = "document.getElementById('back')"
ASKED = "document.getElementById('asked')"
MODE = "document.getElementById('mode').textContent"
HELD = "document.querySelector('.view').classList.contains('held')"
OUTLINE = (f"(s => `${{s.outlineWidth}} ${{s.outlineStyle}} ${{s.outlineColor}}`)"
           f"(getComputedStyle({CANVAS}))")
RECT = f"JSON.stringify({CANVAS}.getBoundingClientRect())"
WATCHING = "You are watching; nothing you type is sent."
NOTHING = "Nothing you type is sent."
UNSURE = "hostbox could not confirm the agent stopped. Press Take control to try again."


def made(tab, name: str, template: str = "big") -> str:
    body, key = {"name": name, "templateId": template}, {"Idempotency-Key": name}
    made = tab.owner.post("/v1/machines", json=body, headers=key).json()
    done = lambda: tab.owner.get(f"/v1/operations/{made['id']}").json()["state"]  # noqa: E731
    until(lambda: done() == "succeeded", "a running machine")
    return made["machineId"]


def opened(tab, name: str, key: str = "p") -> None:
    tab("Emulation.setDeviceMetricsOverride", width=1280, height=832,
        deviceScaleFactor=1, mobile=False)  # fmt: skip
    code = tab.owner.post("/v1/admin/pair", headers={"Idempotency-Key": key}).json()
    tab("Page.navigate", url=f"{tab.url}/m/{name}/screen#{code['code']}")


def shot(tab, name: str) -> None:
    if folder := os.environ.get("HOSTBOX_SHOTS"):
        for theme in ("dark", "light"):
            themed(tab, theme)
            png = tab("Page.captureScreenshot", format="png")["data"]
            (Path(folder) / f"{name}-{theme}.png").write_bytes(base64.b64decode(png))
        themed(tab, "")


def themed(tab, theme: str) -> None:
    told = [{"name": "prefers-color-scheme", "value": theme}] if theme else []
    tab("Emulation.setEmulatedMedia", features=told)


def told(tab, state: str, reason: str = "") -> list[str]:
    asked = f"m.told({json.dumps(state)}, 'desk', {json.dumps(reason)})"
    read = f"import('/web/screen.js').then((m) => {asked})"
    found = tab("Runtime.evaluate", expression=read, awaitPromise=True,
                returnByValue=True)  # fmt: skip
    return found["result"]["value"]


def test_the_viewer_says_how_to_start_the_screen_then_paints_it(page):  # noqa: F811
    machine = made(page, "desk")
    opened(page, "desk")
    page.until(f"{SAID} === 'not started'")
    assert page.js(BODY) == f"desk's screen is not running. {AGAIN}"
    assert page.js(CODE) == "hostbox desktop start desk"
    assert page.js("location.href") == f"{page.url}/m/desk/screen"
    assert page.js("document.querySelector('.line a').getAttribute('href')") == "/"
    assert page.js("document.title") == "desk screen · hostbox"
    assert page.js(f"{SIZE}.hidden") and page.js(f"{CANVAS}.hidden")
    shot(page, "not-started")
    start = {"action": "start", "width": 1024, "height": 768}
    page.owner.post(f"/v1/machines/{machine}/desktop", json=start)
    page.until(f"{SAID} === 'connected'")
    page.until(f"{PIXEL}.join() === '{','.join(map(str, [*PAINTED[:3], 255]))}'")
    assert page.js(f"{SIZE}.textContent") == "·1024 × 768"
    assert not page.js(f"{SIZE}.hidden") and page.js(f"{WHY}.hidden")
    assert not page.js(STALE) and page.js(SEEN) == "1"
    shot(page, "connected")
    page.owner.post(f"/v1/machines/{machine}/desktop", json={"action": "stop"})
    page.until(f"{SAID} === 'reconnecting'")
    assert page.js(STALE) and page.js(SEEN) == "0.35"
    assert not page.js(f"{CANVAS}.hidden") and page.js(f"{SIZE}.hidden")
    shot(page, "reconnecting")
    page.until(f"{SAID} === 'not started'")
    assert page.js(STALE)
    sure = {"Idempotency-Key": "d", "X-Confirm-Delete": "desk"}
    assert page.owner.delete(f"/v1/machines/{machine}", headers=sure).is_success
    page.until(f"{SAID} === 'not found'")
    assert page.js(BODY) == "There is no machine named desk."


def test_a_stopped_machine_says_so_and_how_to_start_it(page):  # noqa: F811
    machine = made(page, "desk")
    page.owner.post(f"/v1/machines/{machine}/stop", headers={"Idempotency-Key": "s"})
    state = lambda: page.owner.get(f"/v1/machines/{machine}").json()["state"]  # noqa: E731
    until(lambda: state() == "stopped", "a stopped machine")
    opened(page, "desk")
    page.until(f"{SAID} === 'stopped'")
    assert page.js(BODY) == f"desk is stopped. {AGAIN}"
    assert page.js(CODE) == "hostbox start desk"
    line = "getComputedStyle(document.querySelector('.line')).backgroundColor"
    themed(page, "light")
    assert page.js(line) == "rgb(255, 255, 255)"
    themed(page, "")
    shot(page, "stopped")


def test_a_machine_with_no_desktop_says_so_and_every_state_has_words(page):  # noqa: F811
    made(page, "plain", template="base")
    opened(page, "plain")
    page.until(f"{SAID} === 'no screen'")
    assert page.js(CODE) == "hostbox create --name NAME --template desktop"
    granted = ["clipboardReadWrite", "clipboardSanitizedWrite"]
    page("Browser.grantPermissions", origin=page.url, permissions=granted)
    page.click("#why [data-copy]")
    page.until("document.querySelector('#why [data-copy]').textContent === 'Copied'")
    words = {
        "connecting": ["a pulse", "", ""],
        "connected": ["g", "", ""],
        "reconnecting": ["a pulse", "Lost the connection to hostboxd. Trying again.",
                         ""],
        "not started": ["", f"desk's screen is not running. {AGAIN}",
                        "hostbox desktop start desk"],
        "stopped": ["", f"desk is stopped. {AGAIN}", "hostbox start desk"],
        "no screen": ["", "desk has no screen. Its template has no desktop; make a "
                      "machine from one that does:",
                      "hostbox create --name NAME --template desktop"],
        "not found": ["", "There is no machine named desk.", ""],
        "can't show this screen": ["r", "The screen sent what this viewer cannot read: "
                                   "a reason. Reload to try again.", ""],
    }  # fmt: skip
    why = {"can't show this screen": "a reason"}
    assert {state: told(page, state, why.get(state, "")) for state in words} == words
    assert told(page, "reconnecting", "hostboxd did not answer.")[1] == (
        "hostboxd did not answer."
    )


def test_the_pool_shows_who_asks_for_a_person_and_links_its_screen(page):  # noqa: F811
    made(page, "base-box", "base")
    desk = f"/v1/machines/{made(page, 'desk')}/desktop"
    page.owner.post(desk, json={"action": "start"})
    reason = "Sign in to the bank with your passkey, then hand back"
    page.owner.post(desk, json={"action": "request_human", "reason": reason})
    page("Emulation.setDeviceMetricsOverride", width=1280, height=832,
         deviceScaleFactor=1, mobile=False)  # fmt: skip
    signed_in(page)
    first = "document.querySelector('#pool tbody tr')"
    assert page.js(f"{first}.dataset.machine") == desk.split("/")[3]
    assert reason in page.js("document.querySelector('tr.asking').textContent")
    shot(page, "pool-asks")
    page.click("tr.asking a")
    page.until("location.pathname.startsWith('/m/')")
    assert page.js("location.pathname") == f"/m/{desk.split('/')[3]}"
    framed = "document.querySelector('iframe').contentDocument"
    page.until(f"{framed}?.getElementById('asked')?.textContent.includes('passkey')")


def since(tab, desk: str) -> str:
    """When the controller took the screen, as the page's clock shows it."""
    at = tab.owner.post(desk, json={"action": "status"}).json()["controllerSince"]
    return tab.js(f"new Date({json.dumps(at)}).toTimeString().slice(0, 5)")


def typed(tab, text: str) -> bytes:
    """Keys as Chrome sends a focused page them, and the input the guest heard since.

    Losing or taking control swaps the page's connection, and the new one's
    handshake may reach the guest while this types: it is not input."""
    memory = next(iter(tab.runtime._host.instances.values())).memory
    memory.tmp.pop(PRESSED, None)
    for letter in text:
        for kind in ("keyDown", "keyUp"):
            tab("Input.dispatchKeyEvent", type=kind, key=letter, text=letter,
                code=f"Key{letter.upper()}")  # fmt: skip
    settle = "new Promise((done) => setTimeout(done, 300))"
    tab("Runtime.evaluate", expression=settle, awaitPromise=True)
    return memory.tmp.get(PRESSED, b"")


def offline(tab, cut: bool) -> None:
    """No request leaves the page, and the screen's connections end at the guest."""
    tab("Network.enable")
    tab("Network.emulateNetworkConditions", offline=cut, latency=0,
        downloadThroughput=-1, uploadThroughput=-1)  # fmt: skip
    memory = next(iter(tab.runtime._host.instances.values())).memory
    for viewer in list(memory.viewers) if cut else ():
        viewer.get_extra_info("socket").shutdown(socket.SHUT_RDWR)


def narrow(tab, name: str) -> None:
    for width in (390, 1280):
        tab("Emulation.setDeviceMetricsOverride", width=width, height=832,
            deviceScaleFactor=1, mobile=False)  # fmt: skip
        if width == 390:
            assert tab.js(f"{SIZE}.offsetWidth") == 0
            shot(tab, f"{name}-390")


def check_control_style(tab, *, focused: bool) -> None:
    style = "solid" if focused else "dashed"
    for theme, amber in (("dark", "rgb(251, 191, 36)"), ("light", "rgb(180, 83, 9)")):
        themed(tab, theme)
        assert tab.js(OUTLINE) == f"3px {style} {amber}"
        background = tab.js(f"getComputedStyle({ROW}).backgroundColor")
        if focused:
            assert background != tab.js(PANEL)
            assert tab.js(f"getComputedStyle({LINE}.firstChild).color") == amber
        else:
            assert background == tab.js(PANEL)
    themed(tab, "")


def test_a_person_takes_control_types_and_hands_back(page, monkeypatch):  # noqa: F811
    desk = f"/v1/machines/{made(page, 'desk')}/desktop"
    page.owner.post(desk, json={"action": "start", "width": 1024, "height": 768})
    reason = "Sign in with the passkey, then hand back"
    page.owner.post(desk, json={"action": "request_human", "reason": reason})
    opened(page, "desk")
    page.until(f"{SAID} === 'connected' && {ASKED}.textContent !== ''")
    took = since(page, desk)
    assert page.js(HOLDS) == f"The agent has had control since {took}. {WATCHING}"
    assert page.js(f"{ASKED}.textContent") == f"Asks for a person: {reason}"
    assert page.js(f"{TAKE}.textContent") == "Take control" and not page.js(HELD)
    box = page.js(RECT)
    shot(page, "control-agent")
    runtime, original = page.runtime, page.runtime.exec

    observed = threading.Event()

    async def survives(instance, spec):
        if spec.argv[-1] == INPUT:
            assert await asyncio.to_thread(observed.wait, 15)
            return _finished(1)
        return await original(instance, spec)

    runtime.exec = survives
    try:
        page.click("#take")
        page.until(f"{HOLDS}.startsWith('Taking control.')")
        assert page.js(HOLDS) == "Taking control. Nothing you type is sent yet."
        assert page.js(f"{TAKE}.disabled")
        shot(page, "control-taking")
    finally:
        observed.set()
    page.until(f"{HOLDS}.startsWith('Not in control.')")
    assert page.js(HOLDS) == f"Not in control. Nothing you type is sent. {UNSURE}"
    assert "may still be running" in page.js(f"{LINE}.title") and not page.js(HELD)
    assert page.js(f"{TAKE}.textContent") == "Take control"
    assert not page.js(f"{TAKE}.disabled") and not page.js(f"{BACK}.hidden")
    assert typed(page, "no") == b"" and page.js(RECT) == box
    shot(page, "control-unsure")
    narrow(page, "control-unsure")
    runtime.exec = original
    page.click("#take")
    page.until(f"{HELD} && {HOLDS}.startsWith('You have control.')")
    assert page.js(HOLDS) == "You have control. What you type goes to this screen."
    assert page.js(f"document.activeElement === {CANVAS}")
    assert page.js(f"{TAKE}.textContent") == "Hand back" and page.js(f"{BACK}.hidden")
    assert page.js(f"{TAKE}.title").startswith("The agent gets control back.")
    check_control_style(page, focused=True)
    assert page.js(MODE) == "you control" and page.js(RECT) == box
    assert page.js("document.title") == "you control · desk screen · hostbox"
    heard = typed(page, "hi")
    assert bytes([4, 1, 0, 0, 0, 0, 0, ord("h")]) in heard
    assert bytes([4, 0, 0, 0, 0, 0, 0, ord("i")]) in heard
    shot(page, "control-yours-focused")
    narrow(page, "control-yours")
    page.click(".line b")
    page.until(f"{HOLDS}.startsWith('You have control, but the screen is not')")
    assert page.js(HOLDS).endswith("not selected. Click the screen to type.")
    check_control_style(page, focused=False)
    assert typed(page, "x") == b""
    shot(page, "control-yours-not-focused")
    page.click("#screen")
    page.until(f"{HOLDS}.startsWith('You have control.')")
    offline(page, True)
    page.until(f"{HOLDS}.startsWith('You have control, but the screen is disc')")
    assert page.js(HOLDS).endswith("Nothing you type is sent until it is back.")
    assert page.js(MODE) == "view only" and not page.js(HELD)
    assert page.js(f"{LINE}.getAttribute('role')") == "alert"
    shot(page, "control-yours-disconnected")
    offline(page, False)
    page.until(f"{HOLDS}.startsWith('You have control.')")
    page.owner.post(desk, json={"action": "takeover"})
    page.until(f"{HOLDS}.startsWith('Another window took control at')")
    assert page.js(HOLDS).endswith(". Nothing you type is sent from here. "
                                   "Take control takes it back.")  # fmt: skip
    assert typed(page, "x") == b"" and not page.js(HELD)
    shot(page, "control-other")
    page.click("#take")
    page.until(f"{HOLDS}.startsWith('You have control.')")
    with monkeypatch.context() as short:
        short.setattr(control, "LAPSE", timedelta(seconds=1))
        offline(page, True)
        page.until(f"{HOLDS}.startsWith('You have control, but')")

        def lapsed():
            status = page.owner.post(desk, json={"action": "status"}).json()
            return status["controller"] == "agent"

        until(lapsed, "control to lapse while the viewer is offline")
    offline(page, False)
    page.until(f"{HOLDS}.startsWith('This page lost the screen at')")
    assert page.js(HOLDS).endswith(", so the agent has control again. " + NOTHING)
    shot(page, "control-lapsed")
    page.until(f"{SAID} === 'connected' && !{TAKE}.disabled")
    page.click("#take")
    page.until(HELD)
    page.click("#take")
    page.until(f"{HOLDS}.startsWith('The agent has had control since')")
    assert page.js(f"{TAKE}.textContent") == "Take control" and not page.js(HELD)
    assert typed(page, "z") == b""
    status = page.owner.post(desk, json={"action": "status"}).json()
    assert status["controller"] == "agent" and status["humanRequested"] is None
    page.owner.post(desk, json={"action": "request_human", "reason": reason})
    page.owner.post(desk, json={"action": "stop"})
    page.until(f"{SAID} === 'not started' && {TAKE}.disabled")
    assert page.js(HOLDS) == "No one has control: the screen is not running."
    assert page.js(f"{ASKED}.hidden")
    shot(page, "control-stopped")


def test_the_machine_page_frames_the_viewer_signed_in_once(page):  # noqa: F811
    machine = made(page, "desk")
    page.owner.post(f"/v1/machines/{machine}/desktop", json={"action": "start"})
    opened(page, "desk")
    page.until(f"{SAID} === 'connected'")
    page("Page.navigate", url=f"{page.url}/m/desk")
    framed = "document.querySelector('iframe').contentDocument"
    page.until(f"{framed}?.getElementById('said')?.textContent === 'connected'")
    painted = ",".join(map(str, [*PAINTED[:3], 255]))
    page.until(f"{PIXEL.replace('document.', framed + '.')}.join() === '{painted}'")
    assert page.js(f"{framed}.getElementById('take').disabled") is False
    shot(page, "machine-page")
    assert page.js(f"{framed}.querySelector('.line a')") is None
    edge = "getBoundingClientRect().bottom"
    line = f"document.querySelector('iframe').{edge.replace('bottom', 'top')}"
    line += f" + {framed}.querySelector('.line').{edge}"
    assert page.js(line) == page.js(f"document.querySelector('.side .ph').{edge}")
    page.js("document.querySelector('.line a').click()")
    page.until("location.pathname === '/' && !!document.getElementById('pool')")


# Set once the page shows what its round waits for, by the wall clock the test reads.
SHOWN = """window.at = 0;
new MutationObserver(() => window.at ||= window.when?.() && Date.now()).observe(
  document.body, {subtree: true, childList: true, characterData: true, attributes: true}
)"""


def test_the_page_shows_a_change_of_control_as_it_happens_and_waits_no_more(page):  # noqa: F811
    """From the call that moves control to the page saying so, 20 times; the page
    holds one wait, which ends with the page."""
    machine = made(page, "desk")
    desk = f"/v1/machines/{machine}/desktop"
    page.owner.post(desk, json={"action": "start"})
    opened(page, "desk")
    page.until(f"{SAID} === 'connected'")
    page.js(SHOWN)
    steps = [
        ({"action": "request_human", "reason": "a passkey"}, f"!{ASKED}.hidden"),
        ({"action": "takeover"}, f"{HOLDS}.startsWith('Another window')"),
        ({"action": "handback"}, f"{HOLDS}.startsWith('The agent has had')"),
    ]
    control = page.app.state.controls[machine]
    took = []
    for step in range(20):
        body, shown = steps[step % 3]
        until(lambda: control.waiting == 1, "the viewer has one status wait")
        page.js(f"window.at = 0; window.when = () => {shown}")
        began = time.time() * 1000
        page.owner.post(desk, json=body)
        page.until("window.at")
        took.append(page.js("window.at") - began)
    took.sort()
    print(f"\nshown after the call, ms: median {statistics.median(took):.0f}, "
          f"worst {took[-1]:.0f}")  # fmt: skip
    assert took[-1] < 500
    until(lambda: control.waiting == 1, "the viewer resumed its wait")
    page("Page.navigate", url="about:blank")
    until(lambda: control.waiting == 0, "the wait ended with the page")
