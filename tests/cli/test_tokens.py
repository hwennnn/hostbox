import argparse
import json
import re
import stat

import httpx
import pytest

from hostbox.cli.tokens import create, paste, rotate_owner
from hostbox.client.client import Client, HostboxError

VALUE = re.compile(r"hba_[A-Za-z0-9_-]{43}")


def made(hostbox, name, *flags):
    done = hostbox("token", "create", name, *flags)
    assert done.returncode == 0, done.stderr
    return done.stdout


def test_create_prints_the_value_once(hostbox):
    said = made(hostbox, "laptop-claude")
    lines = said.splitlines()
    assert re.fullmatch(
        r"Token laptop-claude, scope own, 4 machines at most, "
        r"expires \d{4}-\d\d-\d\d\.",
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


def test_rotate_owner_syncs_the_token_before_and_after_its_rename(
    tmp_path, monkeypatch, synced
):
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(tmp_path))
    (tmp_path / "token").write_text("hbo_old")
    rotate_owner(None, argparse.Namespace(host=None, json=True))
    assert synced == ["fsync file", "rename", "fsync folder"]


def test_a_code_made_before_rotate_owner_does_not_pair_after_it(hostbox):
    code = re.search(r"\w{4}-\w{4}", hostbox("pair").stdout)[0]
    assert hostbox("token", "rotate-owner").returncode == 0
    sent = {"Host": hostbox.url[7:], "Content-Type": "application/json"}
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


def test_connect_saves_no_owner_token(hostbox):
    assert hostbox("create", "--name", "m").returncode == 0
    for flags in ((), ("--machine", "m", "--name", "pinned")):
        joined = hostbox("connect", "local", *flags)
        assert joined.returncode == 0, joined.stderr
    hosts = hostbox.home / ".hostbox" / "hosts"
    saved = "".join(p.read_text() for p in hosts.glob("*.toml"))
    assert "hbo_" not in saved and len(VALUE.findall(saved)) == 2
    rows = json.loads(hostbox("token", "ls", "--json").stdout)["tokens"]
    assert sorted(r["scope"] for r in rows) == ["machine", "own"]
    pinned = hostbox("ls", "--host", "pinned")
    assert (pinned.returncode, "permission_denied" in pinned.stderr) == (3, True)
    assert hostbox("get", "m", "--host", "pinned").returncode == 0
    assert hostbox("ls", "--host", "local").returncode == 0


def test_an_empty_machine_is_refused_before_any_token_is_made(hostbox):
    for argv in (
        ("connect", "local", "--machine", ""),
        ("token", "create", "t", "--machine", " "),
        ("mcp", "--machine", ""),
    ):
        refused = hostbox(*argv)
        assert refused.returncode == 2, (argv, refused.stderr)
        assert "--machine" in refused.stderr
    assert not list((hostbox.home / ".hostbox").glob("hosts/*.toml"))
    assert json.loads(hostbox("token", "ls", "--json").stdout)["tokens"] == []


def test_a_scoped_connect_prints_a_scoped_mcp_entry(hostbox):
    assert hostbox("create", "--name", "m").returncode == 0
    joined = hostbox("connect", "local", "--machine", "m", "--name", "p", "--json")
    entry = json.loads(joined.stdout)["mcp"]
    assert entry["args"] == ["mcp", "--host", "p", "--machine", "m"]
    plain = json.loads(hostbox("connect", "local", "--name", "q", "--json").stdout)
    assert plain["mcp"]["args"] == ["mcp", "--host", "q"]


class Minting:
    url = "http://127.0.0.1:8817"

    def __init__(self):
        self.made = []

    def create_token(self, body):
        self.made.append(body)
        x = {"scope": "own", "maxMachines": 4, "machineId": None, "expiresAt": None}
        return x | {"name": body["name"], "token": f"hba_{'v' * 43}"}


def test_a_malformed_config_never_loses_a_new_token(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOSTBOX_CONFIG_DIR", str(tmp_path))
    monkeypatch.delenv("HOSTBOX_HOST", raising=False)
    (tmp_path / "config.toml").write_text("[server\n")
    flags = dict(name="t", expires="90d", machine=None, scope="own",
                 max_machines=None, host=None)  # fmt: skip
    client = Minting()
    create(client, argparse.Namespace(json=True, **flags))
    assert json.loads(capsys.readouterr().out)["token"] == f"hba_{'v' * 43}"
    client = Minting()
    with pytest.raises(HostboxError, match="allowed_hosts"):
        create(client, argparse.Namespace(json=False, **flags))
    assert client.made == []
