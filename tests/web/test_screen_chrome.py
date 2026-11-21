"""The viewer in a real headless Chrome, against the fake runtime's VNC server.

HOSTBOX_SHOTS=DIR saves what the page looked like in each state, in the dark
and the light theme."""

import base64
import json
import os
from pathlib import Path

from test_pool_script import chrome, page, pytestmark, until  # noqa: F401

from hostbox.runtime.fake import PAINTED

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


def made(tab, name: str, template: str = "big") -> str:
    body, key = {"name": name, "templateId": template}, {"Idempotency-Key": name}
    made = tab.owner.post("/v1/machines", json=body, headers=key).json()
    done = lambda: tab.owner.get(f"/v1/operations/{made['id']}").json()["state"]  # noqa: E731
    until(lambda: done() == "succeeded", "a running machine")
    return made["machineId"]


def opened(tab, name: str) -> None:
    tab("Emulation.setDeviceMetricsOverride", width=1280, height=832,
        deviceScaleFactor=1, mobile=False)  # fmt: skip
    code = tab.owner.post("/v1/admin/pair", headers={"Idempotency-Key": "p"}).json()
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
