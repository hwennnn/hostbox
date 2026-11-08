import json
import re

from repo_docs import ROOT

README = (ROOT / "README.md").read_text()
SECTIONS = [
    "Install",
    "Quick start",
    "What it is good for",
    "Security",
    "Known limitations",
    "Docs",
    "Contributing",
    "Reporting a vulnerability",
    "License",
]


def test_opens_with_the_name_the_pitch_and_the_warning():
    head = README.split("## ")[0]
    assert head.startswith("# hostbox\n")
    assert "Experimental: in active development" in head


def test_sections_are_in_order():
    assert re.findall(r"^## (.+)$", README, re.MULTILINE) == SECTIONS


def test_badges_are_ci_and_license_only():
    assert re.findall(r"\[!\[([^\]]+)\]", README) == ["CI", "License"]


def test_offers_no_piped_root_install():
    assert re.findall(r"\|\s*sudo\b", README) == []


def test_the_mcp_entry_goes_in_mcp_servers_over_stdio():
    block = re.search(r"^```json\n(.+?)^```", README, re.MULTILINE | re.DOTALL)
    assert json.loads(block[1])["mcpServers"]["hostbox"]["command"] == "hostbox"
    assert "stdio" in README


def test_says_how_another_computer_gets_hostbox():
    assert "uv tool install" in README


def test_names_what_connect_saves():
    assert "~/.hostbox/hosts/" in README


def test_says_how_long_the_attacks_take():
    assert "about 12 minutes" in README
