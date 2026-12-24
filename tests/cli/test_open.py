import json
import os
import re
import shlex
import sys
from argparse import Namespace
from pathlib import Path
from time import monotonic, sleep, time

import httpx
import pytest
from test_pair import Hostboxd

from hostbox.cli import connect
from hostbox.client.client import Client

# What a browser sends for the address a page in a file sends it on to.
FOLLOWED = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document"}  # fmt: skip


def local_page(address: str) -> Path:
    page = Path.from_uri(address)
    if page.as_uri() != address or ".." in page.parts:
        raise ValueError("expected a local file URI from Path.as_uri()")
    return page


def followed(address: str, held: str | None = None) -> str:
    """Where the page at a file:// address sends the browser."""
    if held is None:
        held = local_page(address).read_text()
    return json.loads(re.search(r"location\.replace\((.+)\)</script>", held)[1])


def test_followed_reads_only_the_local_file_uri_once(tmp_path):
    page = tmp_path / "space %20 %2F %2e%2e.html"
    page.write_text('<script>location.replace("about:blank")</script>')
    assert followed(page.as_uri()) == "about:blank"
    with pytest.raises(ValueError):
        local_page((tmp_path / ".." / "other").as_uri())
    with pytest.raises(ValueError):
        local_page(page.as_uri().replace("%252F", "%2F"))
    for prefix in ("https://example.invalid", "file://example.invalid"):
        with pytest.raises(ValueError):
            followed(prefix + page.as_uri().removeprefix("file://"))


def browser_at(tmp_path) -> tuple[Path, str]:
    """Record the page as it opens. Never fall back to a desktop browser."""
    seen, browser = tmp_path / "opened", tmp_path / "browser"
    browser.write_text(
        "import json, sys\nfrom pathlib import Path\n"
        "page = Path.from_uri(sys.argv[1])\n"
        "assert page.as_uri() == sys.argv[1] and '..' not in page.parts\n"
        "record = json.dumps([sys.argv, page.read_text()])\n"
        "Path(__file__).with_name('opened').write_text(record)\n"
    )
    # webbrowser splits BROWSER on the path separator before parsing quotes.
    command = shlex.join([sys.executable, str(browser)])
    assert os.pathsep not in command and "%s" not in command
    fallback = shlex.join([sys.executable, "-c", "pass", "%s"])
    return seen, command + " %s" + os.pathsep + fallback


def test_open_hands_the_page_its_code_in_a_file_only_this_user_reads(tmp_path):
    seen, browser = browser_at(tmp_path)
    hostboxd = Hostboxd(tmp_path).start()
    folder = hostboxd.home / ".hostbox/open"
    folder.mkdir(parents=True)
    (old := folder / f"{'a' * 32}.html").write_text("an ended code")
    os.utime(old, (time() - 601, time() - 601))
    try:
        opened = hostboxd("open", "--json", BROWSER=browser)
        assert opened.returncode == 0, opened.stderr
        argv, held = json.loads(seen.read_text())
        page, _, given = followed(argv[1], held).partition("#")
        assert page == f"{hostboxd.url}/" == json.loads(opened.stdout)["url"]
        assert given and not any(given in arg for arg in argv)
        (held,) = folder.iterdir()
        assert argv[1:] == [held.as_uri()] and not old.exists()
        assert (folder.stat().st_mode & 0o777, held.stat().st_mode & 0o777) == (
            0o700, 0o600)
        assert given not in opened.stdout + opened.stderr
        fresh = httpx.Client(base_url=page, headers={"Host": hostboxd.host})
        assert 'id="signin"' in fresh.get("/", headers=FOLLOWED).text
        own = {"Origin": f"http://{hostboxd.host}"}
        signed = fresh.post("/v1/session", json={"code": given}, headers=own)
        assert signed.status_code == 204, signed.text
        assert 'id="signin"' not in fresh.get("/").text
    finally:
        hostboxd.halt()


def interrupted(_: float) -> None:
    raise KeyboardInterrupt


class Tunneled(httpx.MockTransport):
    def for_a_browser(self, url: str) -> str:
        return url.replace("127.0.0.1:8817", "127.0.0.1:5")


def test_open_on_an_ssh_host_serves_the_dashboard_until_ctrl_c(monkeypatch, capsys):
    opened, handed = [], []

    def browse(address):
        handed.append(local_page(address))
        assert handed[-1].is_file()
        return opened.append(followed(address)) or 1
    monkeypatch.setattr(connect.webbrowser, "open", browse)
    monkeypatch.setattr(connect, "sleep", interrupted)
    code = httpx.Response(200, json={"code": "7K3M-Q9XA", "expiresAt": "soon"})
    tunneled = Tunneled(lambda _: code)
    tunneled = Client("http://127.0.0.1:8817", "hbo_t", transport=tunneled)
    connect.open_page(tunneled, Namespace(json=False))
    assert opened == ["http://127.0.0.1:5/#7K3M-Q9XA"] and not handed[0].exists()
    out, err = capsys.readouterr()
    assert out == "Opened http://127.0.0.1:5/\n" and "7K3M" not in err
    assert err.splitlines() == [
        "Serving http://127.0.0.1:5 through SSH; the page works until Ctrl-C.",
        "Closed http://127.0.0.1:5.",
    ]


def test_open_on_an_ssh_host_that_gives_no_code_stops_with_what_ssh_said(
    monkeypatch, capsys
):  # fmt: skip
    opened = []
    monkeypatch.setattr(connect.webbrowser, "open", opened.append)
    monkeypatch.setattr(connect, "sleep", interrupted)
    monkeypatch.setattr(connect, "load", lambda host: {"address": "ssh://u@h"})
    refused = (1, "", "sudo: a password is required\n")
    monkeypatch.setattr(connect, "on_host", lambda target, *argv: refused)
    no = {
        "error": {
            "code": "permission_denied",
            "message": "no",
            "retryable": False,
            "retryAfterSeconds": None,
            "requestId": "r",
        }
    }
    client = Tunneled(lambda _: httpx.Response(403, json=no))
    client = Client("http://127.0.0.1:8817", "hbo_t", transport=client)
    try:
        connect.open_page(client, Namespace(json=True, chosen="h"))
    except connect.HostboxError as error:
        assert "sudo: a password is required" in error.message
        assert connect.NO_SIGN in error.message
    else:
        raise AssertionError("it served a page no one can sign in to")
    assert opened == [] and capsys.readouterr().out == ""


def test_open_removes_the_page_once_its_code_has_ended(monkeypatch):
    handed = []
    def browse(address):
        page = local_page(address)
        assert page.is_file() and page.parent == Path.home() / ".hostbox/open"
        handed.append(page)
        return len(handed) == 2

    monkeypatch.setattr(connect.webbrowser, "open", browse)
    monkeypatch.setattr(connect, "CODE_SECONDS", 0)
    code = httpx.Response(200, json={"code": "7K3M-Q9XA", "expiresAt": "soon"})
    client = Client("http://127.0.0.1:8817", "hbo_t", transport=Tunneled(lambda _: code)
    )
    client.tunneled = False
    try:
        connect.open_page(client, Namespace(json=True))
    except connect.HostboxError as error:
        assert "no browser opened" in error.message
    held = handed[0]
    assert not held.exists(), "a page no browser opened stays nowhere"
    connect.open_page(client, Namespace(json=True))
    held, ends = handed[1], monotonic() + 10
    while held.exists() and monotonic() < ends:
        sleep(0.05)
    assert not held.exists()


def test_open_changes_nothing_through_a_folder_that_is_a_link(tmp_path, monkeypatch):
    """Its sweep and its mode are for a folder of its own: a link's target, and a
    file there that is not one of its pages, stay as they were."""
    monkeypatch.setattr(connect.Path, "home", lambda: tmp_path)
    (theirs := tmp_path / "documents").mkdir(mode=0o755)
    theirs.chmod(0o755)
    (kept := theirs / "notes.html").write_text("not a page of this command")
    os.utime(kept, (time() - 601, time() - 601))
    (tmp_path / ".hostbox").mkdir()
    (tmp_path / ".hostbox/open").symlink_to(theirs)
    try:
        connect.handed("http://127.0.0.1/#7K3M-Q9XA")
        raise AssertionError("a linked folder took the page")
    except connect.HostboxError as error:
        assert "is a link" in error.message
    assert kept.exists() and theirs.stat().st_mode & 0o777 == 0o755
    (tmp_path / ".hostbox/open").unlink()
    (tmp_path / ".hostbox/open").mkdir()
    (other := tmp_path / ".hostbox/open/notes.html").write_text("someone's file")
    os.utime(other, (time() - 601, time() - 601))
    connect.handed("http://127.0.0.1/#7K3M-Q9XA")
    assert other.exists(), "the sweep takes only pages this command names"
