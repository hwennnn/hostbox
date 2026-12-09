"""The browser's broker in a real desktop through hostboxd on Docker: a snapshot of a
local page, a click by ref, no secret, no port, and nothing of it for agent."""

import re
from time import monotonic, sleep

import pytest
from test_docker_desktop_api import rig  # noqa: F401
from test_up_docker import docker

from hostbox.client.client import HostboxError

pytestmark = pytest.mark.docker
PAGE = """<title>Probe</title><h1 id=h>Sign in</h1>
<input aria-label=Email value=me@ex.test>
<input type=password aria-label=pw-hunter3 value=hunter2>
<input type=hidden name=csrf value=csrf-secret><p aria-hidden=true>aria-secret</p>
<iframe title=Ad srcdoc="<button>Inside</button>"></iframe>
<button onclick="h.textContent='Clicked'">Go</button>"""
# As root in the guest: Chromium's fds 3 and 4 are pipes only the broker shares.
HELD = """
import os, subprocess as sp
def links(pid):
    try:
        return {fd: os.readlink(f"/proc/{pid}/fd/{fd}")
                for fd in os.listdir(f"/proc/{pid}/fd")}
    except FileNotFoundError:
        return {}
on = sp.check_output(["pgrep", "-u", "desktop", "-f", "browser.py serve"], text=True)
off = sp.check_output(["pgrep", "-P", on.strip()], text=True)
ends = {links(off.strip())[fd] for fd in ("3", "4")}
held = {p for p in os.listdir("/proc") if p.isdigit() and ends & {*links(p).values()}}
print(sorted(ends), "held by", sorted(held), "of", on.strip(), off.strip())
assert all(e.startswith("pipe:") for e in ends) and held == {on.strip(), off.strip()}
"""


def snapshot(client, title: str) -> dict:
    began = monotonic()
    while monotonic() - began < 90:
        try:
            page = client.request("GET", "/v1/machines/d/browser/snapshot")
        except HostboxError as error:
            page = {"title": error.error["code"]}
        if page["title"] == title:
            print(f"{title} {monotonic() - began:.1f}s\n{page['snapshot']}")
            return page
        sleep(1)
    raise AssertionError(f"no snapshot titled {title}: {page}")


def test_a_snapshot_and_a_click_by_ref_reach_the_page_and_nothing_else(rig):  # noqa: F811
    assert rig("create", "--name", "d", "--template", "desktop").returncode == 0
    rig.client.desktop("d", {"action": "start"})
    wrote = rig.client.exec("d", {"cmd": "cat >/tmp/p.html; chmod 644 /tmp/p.html",
                                  "stdin": PAGE})  # fmt: skip
    assert wrote["exitCode"] == 0, wrote
    snapshot(rig.client, "about:blank")
    for act in ({"type": "key", "keys": ["ctrl", "l"]},
                {"type": "type", "text": "file:///tmp/p.html"},
                {"type": "key", "keys": ["Return"]}):  # fmt: skip
        rig.client.desktop_action("d", act)
    page = snapshot(rig.client, "Probe")
    lines = page["snapshot"].splitlines()
    go = next(line for line in lines if '"Go"' in line).split("[")[1].split("]")[0]
    assert any(re.match(r"- textbox \[e[0-9]+\] \(password\)$", line) for line in lines)
    assert any(line.startswith('- textbox "Email" [') for line in lines)
    assert ': "me@ex.test"' in page["snapshot"]
    clicked = rig.client.request("POST", "/v1/machines/d/browser/actions",
                                 body={"type": "click", "ref": go})  # fmt: skip
    assert clicked == {"ok": True}
    for _ in range(30):
        again = snapshot(rig.client, "Probe")
        if '"Clicked"' in again["snapshot"]:
            break
        sleep(1)
    assert f'- button "Go" [{go}]' in again["snapshot"]
    for secret in ("hunter", "csrf-secret", "aria-secret"):
        assert secret not in page["snapshot"] + again["snapshot"]
    ports = rig.client.exec("d", {"cmd": "ss -Hltn"})
    print("ss -ltn:", ports)
    assert ports["exitCode"] == 0 and ports["stdout"] == ""
    walls = {"socket": "python3 -c \"import socket; socket.socket(socket.AF_UNIX)"
                       ".connect('/run/hostbox-desktop/browser.sock')\"",
             "fds": "ls /proc/$(pgrep -f -u desktop browser.py | head -1)/fd/",
             "pipe": "cat /proc/$(pgrep -f -u desktop browser.py | head -1)/fd/4"}
    ours = f"label=hostbox.install={rig.install_id}"
    container, = docker("ps", "-q", "-f", ours, "-f", "label=hostbox.machine")
    root = ("exec", "--privileged", "-u", "0", container, "python3", "-c", HELD)
    print(" ".join(docker(*root)))
    for wall, line in walls.items():
        theirs = rig.client.exec("d", {"cmd": line})
        print(wall, theirs["exitCode"], theirs["stderr"].strip()[-120:])
        assert theirs["exitCode"] != 0 and "denied" in theirs["stderr"], wall
