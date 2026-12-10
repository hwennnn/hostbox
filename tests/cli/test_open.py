import json
import os
import re
import sys
from argparse import Namespace
from pathlib import Path
from time import monotonic, sleep, time
from urllib.parse import urlsplit

import httpx
from test_pair import Hostboxd

from hostbox.cli import connect
from hostbox.client.client import Client

# What a browser sends for the address a page in a file sends it on to.
FOLLOWED = {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Dest": "document"}  # fmt: skip


def followed(address: str, held: str | None = None) -> str:
    """Where the page at a file:// address sends the browser."""
    held = held or Path(urlsplit(address).path).read_text()
    return json.loads(re.search(r"location\.replace\((.+)\)</script>", held)[1])


def browser_at(tmp_path) -> tuple[Path, Path]:
    """Records its arguments, and the page it was handed, read as it opens."""
    seen, browser = tmp_path / "opened", tmp_path / "browser"
    read = "from urllib.parse import urlsplit; held = open(urlsplit(sys.argv[1]).path)"
    writes = f"open({str(seen)!r}, 'w').write(json.dumps([sys.argv, held.read()]))"
    browser.write_text(f"#!{sys.executable}\nimport json, sys\n{read}\n{writes}\n")
    browser.chmod(0o755)
    return seen, browser


def test_open_hands_the_page_its_code_in_a_file_only_this_user_reads(tmp_path):
    seen, browser = browser_at(tmp_path)
    hostboxd = Hostboxd(tmp_path).start()
    folder = hostboxd.home / ".hostbox/open"
    folder.mkdir(parents=True)
    (old := folder / f"{'a' * 32}.html").write_text("an ended code")
    os.utime(old, (time() - 601, time() - 601))
    try:
        opened = hostboxd("open", "--json", BROWSER=f"{browser} %s")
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
        handed.append(Path(urlsplit(address).path))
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
    monkeypatch.setattr(connect.webbrowser, "open", handed.append)
    monkeypatch.setattr(connect, "CODE_SECONDS", 0)
    code = httpx.Response(200, json={"code": "7K3M-Q9XA", "expiresAt": "soon"})
    client = Client("http://127.0.0.1:8817", "hbo_t", transport=Tunneled(lambda _: code)
    )
    client.tunneled = False
    try:
        connect.open_page(client, Namespace(json=True))
    except connect.HostboxError as error:
        assert "no browser opened" in error.message
    held = Path(urlsplit(handed[0]).path)
    assert not held.exists(), "a page no browser opened stays nowhere"
    monkeypatch.setattr(connect.webbrowser, "open", lambda u: handed.append(u) or 1)
    connect.open_page(client, Namespace(json=True))
    held, ends = Path(urlsplit(handed[1]).path), monotonic() + 10
    while held.exists() and monotonic() < ends:
        sleep(0.05)
    assert not held.exists()


def test_open_changes_nothing_through_a_folder_that_is_a_link(tmp_path, monkeypatch):
    """Its sweep and its mode are for a folder of its own: a link's target, and a
    file there that is not one of its pages, stay as they were."""
    monkeypatch.setattr(connect.Path, "home", lambda: tmp_path)
    (theirs := tmp_path / "documents").mkdir(mode=0o755)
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
