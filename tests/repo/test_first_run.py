import json
import re

from journey import STEPS
from repo_docs import ROOT

CALL = re.compile(r"`(\w+)` with `(\{.*?\})`")
README = (ROOT / "README.md").read_text()


def readme_steps():
    block = re.search(r"<!-- first-run -->(.+?)<!-- /first-run -->", README, re.DOTALL)
    assert block, "README.md has no <!-- first-run --> block"
    return [(name, json.loads(args)) for name, args in CALL.findall(block[1])]


def test_the_readme_quick_start_is_the_journey():
    assert readme_steps() == list(STEPS)


def test_the_quick_start_holds_the_first_run():
    quick = README.split("## Quick start\n")[1].split("\n## ")[0]
    assert "<!-- first-run -->" in quick
