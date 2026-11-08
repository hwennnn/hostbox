import re
import subprocess

from repo_docs import ROOT

AGENTS = ROOT / "AGENTS.md"


def test_claude_md_imports_agents_md():
    assert (ROOT / "CLAUDE.md").read_text().strip() == "@AGENTS.md"


def test_is_short():
    assert len(AGENTS.read_text().splitlines()) <= 150


def test_commands_exist():
    text = AGENTS.read_text()
    for target in re.findall(r"^make ([\w-]+)", text, re.MULTILINE):
        subprocess.run(["make", "-n", target], cwd=ROOT, check=True)
    for script in re.findall(r"^(scripts/\S+)", text, re.MULTILINE):
        assert (ROOT / script).is_file()
