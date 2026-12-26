import json
import re
from contextlib import nullcontext
from unittest.mock import Mock

from repo_docs import OWN_PATH, ROOT

from hostbox.cli import connect
from hostbox.cli.parser import build
from hostbox.client import hosts
from hostbox.client.client import HostboxError, made_here

README = (ROOT / "README.md").read_text()
SECTIONS = [
    "One task in a machine",
    "Why",
    "What it does",
    "Install",
    "Quick start",
    "When to use hostbox",
    "Security",
    "Known limitations",
    "Next steps",
    "Help and contributing",
    "License",
]


def test_opens_with_the_name_the_pitch_and_the_warning():
    head = README.split("## ")[0]
    icon = '<img src="website/app/icon.svg" width="72" height="72" alt="">'
    assert head.startswith(f"{icon}\n\n# hostbox\n")
    assert (ROOT / "website/app/icon.svg").is_file()
    warning = (
        "hostbox is a toy project, built to learn how containers, microVMs and the "
        "systems around them work. It has not been fully tested in production, "
        "so do not use it as your daily driver."
    )
    assert warning in head
    pages = ("docs/README.md", "docs/spec/README.md", "SECURITY.md", "CONTRIBUTING.md")
    for page in pages:
        assert warning in (ROOT / page).read_text()


def test_sections_are_in_order():
    assert re.findall(r"^## (.+)$", README, re.MULTILINE) == SECTIONS


def test_badges_are_ci_and_license_only():
    assert re.findall(r"\[!\[([^\]]+)\]", README) == ["CI", "License"]
    workflow = f"https://github.com/{OWN_PATH}/actions/workflows/check.yml"
    badge = f"{workflow}/badge.svg?branch=main"
    assert f"[![CI]({badge})]({workflow}?query=branch%3Amain)" in README


def test_offers_no_piped_root_install():
    assert re.findall(r"\|\s*sudo\b", README) == []


def test_manual_mcp_setup_uses_the_paired_host(tmp_path, monkeypatch, capsys):
    setup = (ROOT / "SETUP.md").read_text().split("## 6. ")[1]
    assert "stdio" in setup and "For an MCP client" in setup
    assert "--host local" not in setup and '"local"' not in setup
    monkeypatch.setenv("HOME", str(tmp_path))
    for key in ("HOSTBOX_HOST", "HOSTBOX_URL", "HOSTBOX_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    hosts.save("local", "https://old.example", "fixture", "old")
    hosts.mark("local")
    remote = Mock()
    remote.pair.return_value = {
        "hostname": "lab", "token": "hba_" + "a" * 43, "installId": "12345678",
    }
    monkeypatch.setattr(connect, "client_at", lambda address: nullcontext(remote))
    argv = ["connect", "ssh://user@lab.example", "--pair", "7K3M-Q9XA"]
    args = build(argv).parse_args(argv)
    args.run(None, args)
    entry = json.loads(capsys.readouterr().out.split("For an MCP client:\n")[1])
    assert entry["args"] == ["mcp", "--host", "lab"]
    assert hosts.chosen(None) == "lab"
    assert hosts.chosen(".") is None


def test_first_task_never_deletes_by_name():
    setup = (ROOT / "SETUP.md").read_text().split("## 5. Run a command")[1]
    assert "hostbox rm " not in README + setup
    for line in (
        "hostbox run -- echo hello",
        "hostbox run --host . -- echo hello",
        "hostbox run --host NAME -- uname -a",
    ):
        assert line in README + setup
        argv = line.split()[1:]
        args = build(argv).parse_args(argv)
        args.typed = line
        client = Mock()
        client.create.side_effect = HostboxError(made_here("no_capacity", "full", True))
        assert args.run(client, args) == 125
        client.exec.assert_not_called()
        client.delete.assert_not_called()

        client.create.side_effect = None
        client.create.return_value = {"id": "m_new"}
        client.settle.side_effect = lambda result: result
        client.exec.return_value = dict(
            stdout="", stderr="", truncated=False, exitCode=0
        )
        assert args.run(client, args) == 0
        assert client.exec.call_args.args[0] == "m_new"
        assert client.exec.call_args.args[1]["argv"] == line.split("-- ")[1].split()
        client.delete.assert_called_once_with("m_new", confirm="m_new")


def test_says_how_another_computer_gets_hostbox():
    assert "uv tool install" in README


def test_names_what_connect_saves():
    assert "~/.hostbox/hosts/" in README


def test_says_how_long_the_attacks_take():
    assert "12 to 18 minutes" in README
