import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from test_pool_page import browser, owner, rows, running, store  # noqa: F401

from hostbox.domain.types import MachineState

KV = 'class="kv">state'


def policy(answer) -> dict[str, str]:
    told = answer.headers["content-security-policy"].split("; ")
    return dict(part.split(" ", 1) for part in told)


def desktop(owner, name):  # noqa: F811
    made = owner.post("/v1/machines", json={"name": name, "templateId": "big"}).json()
    while owner.get(f"/v1/operations/{made['id']}").json()["state"] != "succeeded":
        pass
    return made["machineId"]


def broke(store, id, state):  # noqa: F811
    with store.transaction() as tx:
        tx.write_machine(replace(
            tx.machine(id), state=state,
            last_error_at=datetime.now(UTC) - timedelta(minutes=3),
            last_error_code="disk_missing", last_error_message="its <disk> is gone",
        ))  # fmt: skip


def text(html: str) -> str:
    return re.sub(r"<[^>]+>", "", html)


def test_the_machine_page_shows_its_state_template_and_last_error(owner, store):  # noqa: F811
    alpha = running(owner, "alpha")
    page = owner.get("/m/alpha")
    assert page.headers["content-type"].startswith("text/html")
    assert "<title>hostbox · " in page.text and '<a href="/">pool</a>' in page.text
    assert "last error" not in page.text and "None." not in page.text
    shown = text(page.text)
    assert "state running" in shown and "template base" in shown
    order = [shown.index(f) for f in ("template base", "desktop none", "version")]
    assert order == sorted(order)
    assert ">screen<" not in page.text and "<aside" not in page.text
    assert "run</span>" in page.text and "shared kernel" in shown
    broke(store, alpha, MachineState.ERROR)
    page = owner.get("/m/alpha")
    main = page.text
    assert "<aside" not in main and main.index("disk_missing") < main.index(KV)
    assert re.search(r'<span class="muted ago"><span [^>]+>3m</span> ago', main)
    assert "disk_missing its &lt;disk&gt; is gone 3m ago" in text(main)
    assert "hostbox rm alpha" in main and "<iframe" not in page.text
    assert owner.get(f"/m/{alpha}").text == page.text
    assert policy(page)["frame-ancestors"] == "'none'"
    assert owner.get("/m/nobody").status_code == 404
    browser(owner)
    signed_out = owner.get("/m/alpha")
    assert "Sign in to" in signed_out.text and "alpha" not in signed_out.text


def test_a_past_error_stays_beside_the_screen_and_the_frame_drops_the_crumb(
    owner, store  # noqa: F811
):
    zed = desktop(owner, "zed")
    page = owner.get("/m/zed")
    frame = re.findall(r"<iframe[^>]*>", page.text)
    assert len(frame) == 1 and f'src="/m/{zed}/screen?framed=1"' in frame[0]
    assert policy(page)["frame-src"] == "'self'"
    assert ' data-do="' not in page.text and "Take control" not in page.text
    assert "template big" in text(page.text) and "version 1" in text(page.text)
    broke(store, zed, MachineState.RUNNING)
    main, side = owner.get("/m/zed").text.split('<aside class="side">')
    assert "<iframe" in main and "disk_missing" not in main
    assert side.index(KV) < side.index('errline past') < side.index("disk_missing")
    framed = owner.get(f"/m/{zed}/screen?framed=1")
    alone = owner.get(f"/m/{zed}/screen")
    assert policy(framed)["frame-ancestors"] == "'self'"
    assert '<a href="/" target="_top">pool</a>' in alone.text
    assert 'title="zed"' in alone.text and 'class="screen"' in alone.text
    assert "pool</a>" not in framed.text and 'title="zed"' not in framed.text
    assert 'class="screen inset"' in framed.text
    pool = owner.get("/").text
    assert f'<a href="/m/{zed}">zed</a>' in list(rows(pool, "machine").values())[0]
