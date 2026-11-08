import json
import re
import stat

import httpx

from hostbox.cli.tokens import paste
from hostbox.client.client import Client

VALUE = re.compile(r"hba_[A-Za-z0-9_-]{43}")


def made(hostbox, name, *flags):
    done = hostbox("token", "create", name, *flags)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_create_prints_the_value_once(hostbox):
    said = made(hostbox, "laptop-claude")
    lines = said.splitlines()
    assert re.fullmatch(
        r"Token laptop-claude, scope own, 4 machines, expires \d{4}-\d\d-\d\d\.",
        lines[0],
    )
    assert lines[1] == "It is shown once."
    value = VALUE.search(said)[0]
    entry = json.loads(said[said.index("{") :])
    assert entry == {
        "command": "hostbox",
        "args": ["mcp"],
        "env": {"HOSTBOX_URL": hostbox.url, "HOSTBOX_TOKEN": value},
    }
    assert hostbox("ls", HOSTBOX_TOKEN=value).returncode == 0
    again = hostbox("token", "create", "laptop-claude")
    assert (again.returncode, VALUE.search(again.stdout + again.stderr)) == (1, None)
    assert "name_taken" in again.stderr
    shown = json.loads(hostbox("token", "create", "ci", "--all", "--json").stdout)
    assert VALUE.fullmatch(shown["token"]) and shown["scope"] == "all"
    never = hostbox("token", "create", "wide", "--all", "--expires", "never")
    assert (never.returncode, "bad_request" in never.stderr) == (2, True)


def test_ls_never_shows_the_value(hostbox):
    made(hostbox, "a")
    assert hostbox("create", "--name", "m").returncode == 0
    made(hostbox, "b", "--machine", "m", "--expires", "never")
    assert hostbox("token", "revoke", "a").returncode == 0
    listed = hostbox("token", "ls")
    rows = json.loads(hostbox("token", "ls", "--json").stdout)["tokens"]
    assert "hba_" not in listed.stdout + json.dumps(rows)
    assert [r["name"] for r in rows] == ["a", "b"]
    assert [r["scope"] for r in rows] == ["own", "machine"]
    assert rows[0]["revokedAt"] and rows[1]["revokedAt"] is None
    assert listed.stdout.split("\n")[0].split()[:2] == ["NAME", "SCOPE"]
    assert "never" in listed.stdout.splitlines()[2]


def test_rotate_owner_leaves_agent_tokens_working(hostbox):
    value = VALUE.search(made(hostbox, "agent"))[0]
    path = hostbox.home / ".hostbox" / "token"
    old = path.read_text()
    rotated = hostbox("token", "rotate-owner")
    assert rotated.returncode == 0, rotated.stderr
    new = path.read_text()
    assert new != old and new.startswith("hbo_")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert hostbox("ls", HOSTBOX_TOKEN=old).returncode == 3
    assert hostbox("ls").returncode == 0
    assert hostbox("ls", HOSTBOX_TOKEN=value).returncode == 0
    assert hostbox("token", "ls", HOSTBOX_TOKEN=value).returncode == 3


def test_a_code_made_before_rotate_owner_does_not_pair_after_it(hostbox):
    code = re.search(r"\w{4}-\w{4}", hostbox("pair").stdout)[0]
    assert hostbox("token", "rotate-owner").returncode == 0
    sent = {"Host": "127.0.0.1:8817", "Content-Type": "application/json"}
    paired = httpx.post(f"{hostbox.url}/v1/pair", headers=sent, json={"code": code})
    assert paired.status_code == 401 and "hbo_" not in paired.text


def test_the_printed_entry_runs_as_the_agent_on_a_saved_host(hostbox):
    hosts = hostbox.home / ".hostbox" / "hosts"
    hosts.mkdir()
    owner = (hostbox.home / ".hostbox" / "token").read_text()
    saved = f'address = "{hostbox.url}"\ntoken = "{owner}"\ninstall_id = "i"\n'
    (hosts / "saved.toml").write_text(saved)
    said = made(hostbox, "agent", "--host", "saved")
    entry = json.loads(said[said.index("{") :])
    assert entry["args"] == ["mcp", "--host", "saved"]
    assert hostbox("token", "ls", "--host", "saved").returncode == 0
    agent = hostbox("token", "ls", "--host", "saved", **entry["env"])
    assert (agent.returncode, "permission_denied" in agent.stderr) == (3, True)


def test_a_local_create_on_a_tailnet_host_prints_the_tailnet_address(
    tmp_path, monkeypatch
):
    name = "devbox.tail1234.ts.net"
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.toml").write_text(f'[server]\nallowed_hosts = ["{name}"]\n')
    value = f"hba_{'v' * 43}"
    said = paste("http://127.0.0.1:8817", value, None)
    address = f"https://{name}/mcp"
    assert said.startswith(f"  address  {address}\n  token    {value}\n")
    assert f"claude mcp add --transport http hostbox {address}" in said
    assert f'--header "Authorization: Bearer {value}"' in said
    assert '"args"' not in said


def test_a_printed_entry_names_the_daemon_it_was_made_on(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(tmp_path))
    config = '[server]\nallowed_hosts = ["Box.Tail1234.ts.net"]\n'
    (tmp_path / "config.toml").write_text(config)
    url = "http://10.0.0.5:8817"
    elsewhere = json.loads(paste(url, "hba_x", None))
    assert elsewhere["env"] == {"HOSTBOX_URL": url, "HOSTBOX_TOKEN": "hba_x"}
    saved = json.loads(paste("http://127.0.0.1:8817", "hba_x", "devbox"))
    assert saved["args"] == ["mcp", "--host", "devbox"]
    here = paste("http://localhost:8817", "hba_x", None)
    assert "https://box.tail1234.ts.net/mcp" in here


def test_a_printed_entry_keeps_a_local_daemon_on_another_port(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(tmp_path))
    config = '[server]\nallowed_hosts = ["box.tail1234.ts.net"]\n'
    (tmp_path / "config.toml").write_text(config)
    for url in ("http://127.0.0.1:41237", "http://localhost:41237"):
        entry = json.loads(paste(url, "hba_x", None))
        for name, value in entry["env"].items():
            monkeypatch.setenv(name, value)
        assert Client.from_env().url == url
    usual = json.loads(paste("http://127.0.0.1:8817", "hba_x", "devbox"))
    assert usual["env"] == {"HOSTBOX_TOKEN": "hba_x"}
