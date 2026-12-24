import json
import signal
import socket
import subprocess
import sys
from urllib.parse import urlsplit

import httpx
from mcp_agent import Agent
from test_open import browser_at, followed, local_page
from test_owner import ON, connect

SIGN_IN = 'id="signin"'


def browser(here: str, origin: str | None = None) -> httpx.Client:
    """A browser on this computer: no token, and its page's origin on each request."""
    return httpx.Client(base_url=here, headers={"Origin": origin or here})


def test_desktop_view_through_an_ssh_host_opens_its_viewer_here(owner, remote):
    joined = owner("connect", "ssh://user@host", "--name", "devbox")
    assert joined.returncode == 0, joined.stderr
    made = owner("create", "--name", "d", "--template", "desktop", "--host", "devbox")
    assert made.returncode == 0, made.stderr
    assert owner("desktop", "start", "d", "--host", "devbox").returncode == 0
    agent = Agent(owner.env(), "--host", "devbox")
    try:
        link = agent.tool("desktop_view", machine="d")
        page, _, code = link["url"].partition("#")
        split = urlsplit(page)
        assert (split.scheme, split.hostname) == ("http", "127.0.0.1")
        assert split.port not in (8817, urlsplit(remote.url).port)
        here = f"http://{split.netloc}"
        person = browser(here)
        assert SIGN_IN in person.get(split.path).text
        foreign = browser(here, "http://elsewhere.example")
        refused = foreign.post("/v1/session", json={"code": code})
        assert refused.status_code == 403
        assert person.post("/v1/session", json={"code": code}).status_code == 204
        shown = person.get(split.path)
        assert shown.status_code == 200 and SIGN_IN not in shown.text
        policy = shown.headers["content-security-policy"]
        assert f"ws://{split.netloc}/v1/machines/" in policy
        machine = split.path.split("/")[2]
        asked = person.post(f"/v1/machines/{machine}/access", json={"purpose": "vnc"})
        assert asked.status_code == 200 and asked.json()["ticket"]
        again = browser(here).post("/v1/session", json={"code": code})
        assert again.status_code == 401
        later = agent.tool("desktop_view", machine="d")
        assert urlsplit(later["url"]).netloc == split.netloc
    finally:
        assert agent.close() == 0
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", split.port)) != 0


def test_desktop_open_on_an_ssh_host_serves_the_viewer_here_until_ctrl_c(
    owner, remote, keychain, tmp_path
):
    connect(owner, "--owner")
    made = owner("create", "--name", "d", "--template", "desktop", **ON)
    assert made.returncode == 0, made.stderr
    assert owner("desktop", "start", "d", **ON).returncode == 0
    seen, browser_bin = browser_at(tmp_path)
    env = owner.env(**ON | {"HOSTBOX_TOKEN": "", "BROWSER": browser_bin})
    opening = subprocess.Popen(
        [sys.executable, "-m", "hostbox", "desktop", "open", "d"], env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    try:
        printed = opening.stdout.readline()
        assert printed, opening.stderr.read()
        argv, held = json.loads(seen.read_text())
        opened = local_page(argv[1])
        assert opened.is_file() and opened.parent == owner.home / ".hostbox/open"
        page, _, code = followed(argv[1], held).partition("#")
        assert code and code not in argv[1] and "#" not in page
        split = urlsplit(page)
        assert printed.split() == ["Opened", page] and code not in printed
        assert (split.scheme, split.hostname) == ("http", "127.0.0.1")
        assert split.port not in (8817, urlsplit(remote.url).port)
        assert split.path.startswith("/m/") and split.path.endswith("/screen")
        here = f"http://{split.netloc}"
        person = browser(here)
        assert SIGN_IN in person.get(split.path).text
        assert person.post("/v1/session", json={"code": code}).status_code == 204
        shown = person.get(split.path)
        assert shown.status_code == 200 and SIGN_IN not in shown.text
        policy = shown.headers["content-security-policy"]
        assert f"ws://{split.netloc}/v1/machines/" in policy
        assert browser(here).post("/v1/session", json={"code": code}).status_code == 401
        opening.send_signal(signal.SIGINT)
        out, err = opening.communicate(timeout=10)
    finally:
        opening.kill()
    assert opening.returncode == 0, err
    assert f"Serving {here} through SSH" in err and "Ctrl-C" in err
    assert not opened.exists()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", split.port)) != 0
