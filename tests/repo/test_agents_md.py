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


def test_how_to_commands_exist():
    pages = sorted((ROOT / "docs/how-to").glob("*.md"))
    text = "\n".join(page.read_text() for page in pages)
    targets = set(re.findall(r"(?:`|^)make ([a-z][\w-]+)", text, re.MULTILINE))
    scripts = set(re.findall(r"\bscripts/[\w/.-]+\.(?:sh|py|yaml)\b", text))
    assert targets and scripts
    for target in targets:
        subprocess.run(["make", "-n", target], cwd=ROOT, check=True)
    assert [name for name in scripts if not (ROOT / name).is_file()] == []
