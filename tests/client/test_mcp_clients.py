import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tomllib
from argparse import Namespace
from types import SimpleNamespace

import pytest

from hostbox.cli import clients, doctor
from hostbox.cli.main import main
from hostbox.client.hosts import mark, save

TOKEN = "hba_" + "t" * 43
ALL = "claude-code,codex,cursor,vscode,claude-desktop"
# Stand-ins that write where, and as, the real CLIs write a user-scope server.
STUB = """
import json, sys, tomllib
from pathlib import Path
tool, _, verb, *rest = sys.argv[1:]
open(Path.home() / "ran.log", "a").write(json.dumps(sys.argv) + "\\n")
if tool == "claude":
    path, key = Path.home() / ".claude.json", "mcpServers"
    found, name = json.loads(path.read_text()), rest[2]
    entry = json.loads(rest[3]) if verb == "add-json" else None
else:
    path, key = Path.home() / ".codex/config.toml", "mcp_servers"
    found, name = tomllib.loads(path.read_text()), rest[0]
    entry = {"command": rest[2], "args": rest[3:]} if verb == "add" else None
servers = found.setdefault(key, {})
servers.pop(name, None) if entry is None else servers.update({name: entry})
if tool == "claude":
    path.write_text(json.dumps(found))
else:
    path.write_text("".join(
        f"[mcp_servers.{json.dumps(n)}]\\ncommand = {json.dumps(e['command'])}\\n"
        f"args = {json.dumps(e['args'])}\\n" for n, e in servers.items()))
"""
OTHER = {"command": "other", "args": ["--serve"]}
CLI = ("claude-code", "codex")


@pytest.fixture
def laptop(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN", "CODEX_HOME"):
        monkeypatch.delenv(name, raising=False)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "stub.py").write_text(STUB)
    for tool in ("claude", "codex"):
        command = shlex.join([sys.executable, str(stubs / "stub.py"), tool])
        wrapper = f'#!/bin/sh\nexec {command} "$@"\n'
        (stubs / tool).write_text(wrapper)
        (stubs / tool).chmod(0o755)
    monkeypatch.setenv("PATH", str(stubs))
    save("devbox", "ssh://u@h", TOKEN, "install-1", scope="host")
    (tmp_path / ".codex").mkdir()
    codex = '[mcp_servers.other]\ncommand = "other"\nargs = ["--serve"]\n'
    (tmp_path / ".codex/config.toml").write_text(codex)
    for name in ("claude-code", "cursor", "vscode", "claude-desktop"):
        path, key = clients.CLIENTS[name].file(), clients.CLIENTS[name].key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({key: {"other": OTHER}, "kept": 1}))
    (tmp_path / clients.APPS / "Code/User").mkdir(parents=True, exist_ok=True)
    return tmp_path


def servers(name):
    path, key = clients.CLIENTS[name].file(), clients.CLIENTS[name].key
    text = path.read_text()
    return (tomllib.loads(text) if path.suffix == ".toml" else json.loads(text))[key]


def files(home):
    found = (p for p in home.rglob("*") if ".hostbox" not in p.parts)
    return {p: p.read_bytes() for p in found if p.is_file()}


def test_add_to_each_client_then_again_changes_nothing(laptop, capsys):
    assert main(["connect", "--add-to", ALL]) == 0
    for name in clients.CLIENTS:
        found = servers(name)
        assert found["other"]["command"] == "other", name
        assert found["hostbox"]["args"] == ["mcp", "--host", "devbox"], name
    assert servers("vscode")["hostbox"]["tools"] == ["*"]
    assert json.loads(clients.CLIENTS["cursor"].file().read_text())["kept"] == 1
    before = files(laptop)  # Holds ran.log: a second add runs no client's CLI.
    assert not any(b"hba_" in v for v in before.values())
    assert main(["connect", "--add-to", ALL]) == 0
    assert files(laptop) == before
    assert "already there" in capsys.readouterr().out
    assert main(["connect", "--remove-from", ALL]) == 0
    for name in clients.CLIENTS:
        assert servers(name) == {"other": OTHER}, name


def test_a_different_entry_or_a_malformed_file_is_left(laptop, capsys):
    path = clients.CLIENTS["cursor"].file()
    path.write_text(json.dumps({"mcpServers": {"hostbox": OTHER}}))
    before = files(laptop)
    assert main(["connect", "--add-to", "cursor,codex"]) == 2
    assert "--replace" in capsys.readouterr().err
    assert files(laptop) == before
    assert main(["connect", "--add-to", "cursor", "--replace"]) == 0
    assert servers("cursor")["hostbox"]["args"] == ["mcp", "--host", "devbox"]
    backup = json.loads(path.with_name(path.name + ".bak").read_text())
    assert backup["mcpServers"]["hostbox"] == OTHER
    path = clients.CLIENTS["vscode"].file()
    path.write_text('{"servers": {,}')
    assert main(["connect", "--add-to", "codex,vscode"]) == 2
    assert str(path) in capsys.readouterr().err
    assert path.read_text() == '{"servers": {,}'
    assert "hostbox" not in servers("codex")


def test_dry_run_a_missing_client_and_a_host_not_the_default(laptop, capsys):
    clients.CLIENTS["cursor"].file().unlink()
    clients.CLIENTS["cursor"].file().parent.rmdir()
    before = files(laptop)
    assert main(["connect", "--add-to", ALL, "--dry-run"]) == 0
    said = capsys.readouterr().out
    assert files(laptop) == before
    assert "cursor: not installed" in said and "would add hostbox" in said
    assert main(["connect", "--add-to", "cursor"]) == 0
    save("other", "ssh://u@h2", TOKEN, "install-2", scope="host")
    mark("other")
    shutil.rmtree(laptop / ".copilot")
    assert main(["connect", "--add-to", "vscode", "--name", "devbox"]) == 0
    assert servers("vscode")["hostbox-devbox"]["args"] == ["mcp", "--host", "devbox"]


def test_with_no_list_it_asks_on_a_terminal(laptop, monkeypatch, capsys):
    class Typed(io.StringIO):
        def isatty(self):
            return True

    assert main(["connect", "--add-to"]) == 2
    assert "name the clients" in capsys.readouterr().err
    monkeypatch.setattr(sys, "stdin", Typed("n\ny\nn\nn\nn\n"))
    assert main(["connect", "--add-to"]) == 0
    assert "hostbox" in servers("codex") and "hostbox" not in servers("cursor")


def test_connect_then_add_holds_no_token(remote):
    path = clients.CLIENTS["cursor"].file(remote.home)
    path.parent.mkdir(parents=True)
    added = ("connect", "local", "--add-to", "cursor,codex")
    joined = remote(*added, PATH="/usr/bin:/bin")
    assert joined.returncode == 0, joined.stderr
    assert "codex: not installed" in joined.stderr
    entry = json.loads(path.read_text())["mcpServers"]["hostbox"]
    assert entry["args"] == ["mcp", "--host", "local"]
    assert not any(x in path.read_text() for x in ("hba_", "hbo_"))


def test_no_byte_goes_where_others_read_it_nor_past_a_link(laptop, monkeypatch):
    path, seen, real = clients.CLIENTS["cursor"].file(), [], io.open
    secret, target = {"command": "s", "env": {"K": "x"}}, laptop / "dotfiles/mcp.json"
    target.parent.mkdir()
    target.write_text(json.dumps({"mcpServers": {"s": secret}}))
    target.chmod(0o600)
    path.unlink()
    path.symlink_to(target)

    def opened(file, mode="r", *more, **kw):
        f = real(file, mode, *more, **kw)
        seen.append(stat.S_IMODE(os.fstat(f.fileno()).st_mode) if "w" in mode else 0)
        return f

    monkeypatch.setattr(io, "open", opened)
    monkeypatch.setattr("builtins.open", opened)
    old = os.umask(0o022)
    try:
        assert main(["connect", "--add-to", "cursor"]) == 0
    finally:
        os.umask(old)
    assert set(seen) - {0} == {0o600}
    assert path.is_symlink() and set(servers("cursor")) == {"s", "hostbox"}
    assert stat.S_IMODE(target.with_name("mcp.json.bak").stat().st_mode) == 0o600


def test_another_writer_meanwhile_is_kept_or_refused(laptop, monkeypatch, capsys):
    path, left, ours = clients.CLIENTS["cursor"].file(), [1], {}
    bak = path.with_name("mcp.json.bak")

    def dumps(found, **kw):  # another writer, between the read and the write
        if kw and left[0]:
            left[0] -= 1
            keep = {"hostbox": ours} if ours else {}
            path.write_text(json.dumps({"mcpServers": {"editor": left[:], **keep}}))
        return json.dumps(found, **kw)

    monkeypatch.setattr(clients, "json", SimpleNamespace(loads=json.loads, dumps=dumps))
    assert main(["connect", "--add-to", "cursor"]) == 0
    assert set(servers("cursor")) == {"editor", "hostbox"}
    assert f"the file before is {bak}" in capsys.readouterr().out
    assert json.loads(bak.read_text()) == {"mcpServers": {"editor": [0]}}
    held, left[0] = bak.read_bytes(), 9
    ours.update(servers("cursor")["hostbox"])
    assert main(["connect", "--remove-from", "cursor"]) == 2
    assert f"{path} kept changing" in capsys.readouterr().err
    assert set(servers("cursor")) == {"editor", "hostbox"} and bak.read_bytes() == held


@pytest.mark.parametrize("verb", ["--add-to", "--remove-from"])
def test_a_retry_judges_what_it_reads_anew(laptop, monkeypatch, capsys, verb):
    path, real, left = clients.CLIENTS["cursor"].file(), clients.staged, [1]
    custom = {"command": "/opt/custom-service", "args": ["serve"]}
    if verb == "--remove-from":
        assert main(["connect", "--add-to", "cursor"]) == 0

    def staged(*args):  # another program takes the name meanwhile
        made = real(*args)
        if left[0]:
            left[0] = 0
            path.write_text(json.dumps({"mcpServers": {"hostbox": custom}}))
        return made

    monkeypatch.setattr(clients, "staged", staged)
    said = main(["connect", verb, "cursor"]), capsys.readouterr()
    assert servers("cursor") == {"hostbox": custom}
    if verb == "--add-to":
        assert said[0] == 2 and "another server named hostbox now" in said[1].err
    else:
        assert said[0] == 0 and "so it stays" in said[1].out


def test_what_is_not_hostbox_or_runs_otherwise_is_left(laptop, capsys):
    path, args = clients.CLIENTS["cursor"].file(), ["mcp", "--host", "devbox"]
    custom = {"command": "/opt/custom-service", "args": args}
    path.write_text(json.dumps({"mcpServers": {"hostbox": custom}}))
    assert main(["connect", "--remove-from", "cursor"]) == 0
    assert "so it stays" in capsys.readouterr().out
    assert servers("cursor")["hostbox"] == custom
    token = {"command": "hostbox", "args": args, "env": {"HOSTBOX_TOKEN": "x"}}
    path.write_text(json.dumps({"mcpServers": {"hostbox": token}}))
    assert main(["connect", "--add-to", "cursor"]) == 2
    assert "--replace" in capsys.readouterr().err
    path = clients.CLIENTS["vscode"].file()
    path.write_text(text := '{\n // mine\n "servers": {}\n}\n')
    assert main(["connect", "--add-to", "vscode"]) == 2
    assert "remove comments" in capsys.readouterr().err and path.read_text() == text


def test_a_host_keeps_one_entry_found_by_either_name(laptop, capsys):
    assert main(["connect", "--add-to", "cursor,codex"]) == 0 and capsys.readouterr()
    save("other", "ssh://u@other", TOKEN, "install-2", scope="host")
    mark("other")
    assert main(["connect", "--add-to", "cursor,codex", "--name", "devbox"]) == 0
    assert capsys.readouterr().out.count("hostbox is already there") == 2
    assert "hostbox-devbox" not in servers("cursor") | servers("codex")
    assert main(["connect", "--remove-from", "cursor,codex", "--name", "devbox"]) == 0
    assert capsys.readouterr().out.count("removed hostbox at") == 2
    assert servers("cursor") == servers("codex") == {"other": OTHER}
    assert main(["connect", "--add-to", "cursor", "--name", "devbox"]) == 0
    mark("devbox")
    path, found = clients.CLIENTS["cursor"].file(), servers("cursor")
    theirs = {"command": "hostbox", "args": ["mcp", "--host", "other"]}
    path.write_text(json.dumps({"mcpServers": found | {"hostbox": theirs}}))
    assert main(["connect", "--remove-from", "cursor"]) == 0
    assert "removed hostbox-devbox" in capsys.readouterr().out
    assert servers("cursor") == {"other": OTHER, "hostbox": theirs}


def test_a_dotted_host_gets_a_name_every_client_takes(laptop, capsys):
    save("dev.example", "ssh://u@dev", TOKEN, "install-2", scope="host")
    add = ["connect", "--add-to", "claude-code,codex,cursor", "--name", "dev.example"]
    assert main(add) == 0 and capsys.readouterr()
    ran = (laptop / "ran.log").read_text()
    assert "hostbox-dev-example" in ran and "hostbox-dev.example" not in ran
    for each in ("claude-code", "codex", "cursor"):
        assert servers(each)["hostbox-dev-example"]["args"][2] == "dev.example"
    save("dev-example", "ssh://u@dev2", TOKEN, "install-3", scope="host")
    before = files(laptop)
    assert main(["connect", "--add-to", "cursor", "--name", "dev-example"]) != 0
    assert "hostbox mcp --host dev.example" in capsys.readouterr().err
    assert files(laptop) == before
    assert main(["connect", "--remove-from", "cursor", "--name", "dev-example"]) == 0
    assert "so it stays" in capsys.readouterr().out and files(laptop) == before
    gone = ["connect", "--remove-from", "claude-code,codex,cursor"]
    assert main([*gone, "--name", "dev.example"]) == 0
    assert capsys.readouterr().out.count("removed hostbox-dev-example") == 3
    assert servers("cursor") == servers("codex") == {"other": OTHER}


def test_dry_run_says_each_entry_and_command_and_changes_nothing(laptop, capsys):
    before, entry = files(laptop), {"command": "hostbox", "args": ["mcp", "--host"]}
    entry["args"].append("devbox")
    assert main(["connect", "--add-to", ALL, "--dry-run"]) == 0
    said = dict(x.split(": ", 1) for x in capsys.readouterr().out.splitlines())
    assert files(laptop) == before and not (laptop / "ran.log").exists()
    for name, more in (("cursor", {}), ("vscode", {"tools": ["*"]})):
        at = f"would add hostbox at {clients.CLIENTS[name].file()}: "
        assert said[name] == at + json.dumps(more | entry), name
    assert main(["connect", "--add-to", ALL]) == 0 and capsys.readouterr()
    ran = [json.loads(x)[1:] for x in (laptop / "ran.log").read_text().splitlines()]
    for name in CLI:
        assert said[name].endswith(f", which changes {clients.CLIENTS[name].file()}")
    said = {x: said[x].removeprefix("would run ").split(", which") for x in CLI}
    told = [shlex.split(said[x][0]) for x in CLI]
    assert ran == told and told[0][:3] == ["claude", "mcp", "add-json"]
    before = files(laptop)
    assert main(["connect", "--remove-from", ALL, "--dry-run"]) == 0
    said = dict(x.split(": ", 1) for x in capsys.readouterr().out.splitlines())
    assert files(laptop) == before
    claude = "would run claude mcp remove --scope user hostbox, which changes "
    assert said["claude-code"] == claude + str(laptop / ".claude.json")
    cursor = clients.CLIENTS["cursor"].file()
    assert said["cursor"] == f"would remove hostbox at {cursor}"


def test_check_says_each_client_its_host_and_whether_it_answers(remote):
    def file(name, text=None):
        path = clients.CLIENTS[name].file(remote.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text) if text else None
        return path

    (remote.home / clients.APPS / "Code/User").mkdir(parents=True)
    file("cursor")
    (stub := remote.home / "stub/hostbox").parent.mkdir()
    stub.write_text("#!/bin/sh\n")
    stub.chmod(0o755)
    path = f"{stub.parent}:/usr/bin:/bin"
    added = remote("connect", "local", "--add-to", "cursor", PATH=path)
    assert added.returncode == 0, added.stderr
    torn = file("vscode", "{,}")
    file("claude-desktop", json.dumps({"mcpServers": {"other": OTHER}}))
    held = {p: p.read_bytes() for p in remote.home.rglob("*.json") if p.is_file()}
    checked = remote("connect", "--check", PATH=path)
    assert checked.returncode == 0, checked.stderr
    lines = checked.stdout.splitlines()
    assert "cursor: hostbox runs hostbox mcp --host local, which answers" in lines
    assert "claude-desktop: no hostbox server" in lines
    assert "codex: not installed" in lines and "claude-code: not installed" in lines
    assert any(x.startswith("vscode: ") and str(torn) in x for x in lines)
    remote.stop()
    gone = {"command": "/gone/hostbox", "args": ["mcp", "--host", "local"]}
    held[file("claude-desktop", json.dumps({"mcpServers": {"hostbox": gone}}))] = b""
    held = {p: p.read_bytes() for p in held}
    checked = remote("connect", "--check", PATH=path)
    assert checked.returncode == 1, checked.stdout
    down = "cursor: hostbox runs hostbox mcp --host local, which does not answer: "
    assert down in checked.stdout
    left = "claude-desktop: hostbox runs hostbox mcp --host local, but its command "
    assert left + "/gone/hostbox is not there" in checked.stdout
    assert {p: p.read_bytes() for p in held} == held
    assert not list(remote.home.rglob("*.bak"))
    assert remote("connect", "local", "--check").returncode == 2


def test_check_sends_each_host_its_saved_token_never_hostbox_token(laptop, monkeypatch):
    sent = []
    def once(self, method, path, safe, **more):
        sent.append((self.url, method, path, self.headers.get("Authorization")))
        return {}
    monkeypatch.setattr("hostbox.client.client.Client._once", once)
    monkeypatch.setenv("HOSTBOX_TOKEN", "hba_" + "e" * 43)
    save("web", "https://dev.example", TOKEN, "install-2", scope="host")
    save("bare", "https://bare.example", "", "install-3", scope="host")
    assert clients.answer("web") == ""
    assert sent == [("https://dev.example", "GET", "/v1/host", f"Bearer {TOKEN}")]
    assert clients.answer("bare") == "bare has no saved token, so nothing was sent"
    assert len(sent) == 1


def test_doctor_says_each_client_whether_its_entry_works_and_the_fix(
    laptop, monkeypatch, capsys
):
    (laptop / "bin/hostbox").write_text("#!/bin/sh\n")
    (laptop / "bin/hostbox").chmod(0o755)
    shutil.rmtree(clients.CLIENTS["claude-desktop"].file().parent)
    save("down", "https://down.example", TOKEN, "install-2", scope="host")
    asked = []
    monkeypatch.setattr(clients, "answer", lambda h: asked.append(h) or {
        "devbox": "", "down": "connection refused"}[h])  # fmt: skip

    def entry(name, host, command=str(laptop / "bin/hostbox")):
        path, key = clients.CLIENTS[name].file(), clients.CLIENTS[name].key
        held = {"command": command, "args": ["mcp", "--host", host]}
        if path.suffix == ".toml":
            held = {k: json.dumps(v) for k, v in held.items()}
            text = f"[{key}.hostbox]\ncommand = {held['command']}\n"
            path.write_text(text + f"args = {held['args']}\n")
        else:
            path.write_text(json.dumps({key: {"hostbox": held}}))

    def doctored(*flags):
        assert doctor.run(None, Namespace(isolation=False, json=bool(flags))) in (0, 1)
        return capsys.readouterr().out

    entry("cursor", "devbox")
    entry("claude-code", "down")
    entry("codex", "devbox", "/gone/hostbox")
    entry("vscode", "gone-host")
    before = files(laptop)
    told, fix, last = {}, {}, None
    for line in doctored().split("\nClients:\n", 1)[1].splitlines():
        if line.startswith("  next: "):
            fix[last] = line.removeprefix("  next: ")
        elif ": " in line:
            last, told[last] = line.split(": ", 1)
    assert files(laptop) == before and not (laptop / "ran.log").exists()
    assert sorted(asked) == ["devbox", "down"]
    assert told["claude-desktop"] == "not installed"
    assert told["cursor"] == "hostbox runs hostbox mcp --host devbox, which answers"
    assert "claude-desktop" not in fix and "cursor" not in fix
    assert told["claude-code"].endswith("which does not answer: connection refused")
    assert fix["claude-code"] == "hostbox status --host down"
    assert told["codex"].endswith("but its command /gone/hostbox is not there")
    assert fix["codex"] == "hostbox connect --add-to codex --name devbox --replace"
    assert told["vscode"].endswith("but gone-host is not a saved host")
    gone = "hostbox connect --remove-from vscode --name gone-host"
    assert fix["vscode"].endswith(f", or {gone}")
    for each in (fix["codex"], gone):
        assert main(each.split()[1:]) == 0, each
    capsys.readouterr()
    rows = {x["client"]: x for x in json.loads(doctored("--json"))["clients"]}
    assert rows["codex"]["error"] is None and rows["codex"]["fix"] is None
    assert rows["vscode"]["host"] is None
    some = "hostbox connect --add-to vscode --name HOST, with HOST one of devbox, down"
    assert rows["vscode"]["fix"] == some
    assert TOKEN not in json.dumps(rows)
    (laptop / "bin/hostbox").unlink()
    entry("cursor", "devbox", "hostbox")
    cursor = next(x for x in clients.looked() if x["client"] == "cursor")
    assert cursor["said"].endswith("but its command hostbox is not on PATH")
    monkeypatch.setattr(doctor.os, "geteuid", lambda: 0)
    monkeypatch.setenv("SUDO_USER", "owner")
    assert "Clients:" not in doctored() and "clients" not in doctored("--json")


def test_each_next_line_fixes_a_server_under_any_name(laptop, monkeypatch, capsys):
    (laptop / "bin/hostbox").write_text("#!/bin/sh\n")
    (laptop / "bin/hostbox").chmod(0o755)
    monkeypatch.setattr(clients, "answer", lambda h: "")
    cursor, claude = (clients.CLIENTS[x].file() for x in ("cursor", "claude-code"))
    broken = {"command": "/gone/hostbox", "args": ["mcp", "--host", "devbox"]}
    unsaved = {"command": "hostbox", "args": ["mcp", "--host", "gone-host"]}
    cursor.write_text(json.dumps({"mcpServers": {"my-server": broken}}))
    claude.write_text(json.dumps({"mcpServers": {"mine": unsaved}}))
    vscode = clients.CLIENTS["vscode"].file()
    vscode.write_text(json.dumps({"mcpServers": {"hostbox": OTHER}}))
    rows = {x["client"]: x for x in clients.looked()}
    hand = f"remove my-server from {cursor} by hand, as hostbox did not write it"
    then = "then hostbox connect --add-to cursor --name devbox"
    assert rows["cursor"]["fix"] == f"{hand}, {then}"
    away = "claude mcp remove --scope user mine"
    assert rows["claude-code"]["fix"].endswith(f", or {away}")
    taken = f"{vscode} has another server named hostbox, which hostbox did not write"
    assert rows["vscode"]["fix"].startswith(taken)
    cursor.write_text("{}")  # the hand's part of the line
    vscode.write_text("{}")
    for fix in (rows["cursor"]["fix"], away, rows["vscode"]["fix"]):
        words = shlex.split(fix.rsplit(", then ", 1)[-1])
        if words[0] == "hostbox":
            assert main(words[1:]) == 0, fix
        else:
            assert subprocess.run(words).returncode == 0, fix
    capsys.readouterr()
    rows = {x["client"]: x for x in clients.looked()}
    for each in ("cursor", "vscode"):
        assert rows[each]["said"].endswith("which answers") and not rows[each]["fix"]
    assert rows["claude-code"]["said"] == "no hostbox server"
    os.remove(laptop / ".hostbox/hosts/devbox.toml")
    claude.write_text("{}")
    fix = next(x for x in clients.looked() if x["client"] == "claude-code")["fix"]
    assert fix == f"hostbox connect {clients.TARGET} --add-to claude-code"


def test_a_next_line_fixes_a_forgotten_host_and_a_stale_twin(laptop, monkeypatch):
    (laptop / "bin/hostbox").write_text("#!/bin/sh\n")
    (laptop / "bin/hostbox").chmod(0o755)
    monkeypatch.setattr(clients, "answer", lambda h: "")
    cursor = clients.CLIENTS["cursor"].file()

    def entry(command, host="devbox"):
        return {"command": command, "args": ["mcp", "--host", host]}

    def fix(found):
        cursor.write_text(json.dumps({"mcpServers": found}))
        rows = [x for x in clients.looked() if x["client"] == "cursor" and x["error"]]
        return rows[0]["fix"]

    forgotten = fix({"hostbox": entry("/old/hostbox", "forgotten")})
    assert forgotten.startswith(f"hostbox connect {clients.TARGET} --name forgotten")
    healthy = str(laptop / "bin/hostbox")
    stale = fix({"hostbox": entry(healthy), "hostbox-devbox": entry("/old/hostbox")})
    gone = f"remove it from {cursor} by hand"
    said = "another server already runs devbox, so hostbox-devbox goes"
    assert stale == f"{said}: {gone}"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file of mode 000")
def test_a_client_file_it_cannot_read_is_said_and_doctor_goes_on(laptop, capsys):
    cursor = clients.CLIENTS["cursor"].file()
    cursor.chmod(0)
    try:
        row = next(x for x in clients.looked() if x["client"] == "cursor")
        code = doctor.run(None, Namespace(isolation=False, json=False))
    finally:
        cursor.chmod(0o600)
    assert row["said"].startswith(f"cannot read {cursor}") and row["error"]
    said = capsys.readouterr().out
    head, tail = said.split("\nClients:\n", 1)
    assert head.strip() and f"\ncursor: cannot read {cursor}" in f"\n{tail}"
    assert code == 1  # the probe's: this is no host


def test_an_entry_names_this_hostbox_by_path_only_where_path_finds_none(
    tmp_path, monkeypatch
):
    mine = tmp_path / "venv" / "hostbox"
    mine.parent.mkdir()
    mine.write_text("#!/bin/sh\n")
    mine.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [str(mine)])
    assert clients.program() == str(mine)
    monkeypatch.setenv("PATH", str(mine.parent))
    assert clients.program() == "hostbox"
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(sys, "argv", [str(tmp_path / "__main__.py")])
    assert clients.program() == "hostbox"
