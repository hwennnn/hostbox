import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent


def test_markers_are_registered(pytestconfig):
    registered = {line.split(":")[0] for line in pytestconfig.getini("markers")}
    assert {"docker", "load"} <= registered
    assert pytestconfig.getoption("strict_markers")


def test_make_gate_runs_the_commands_agents_md_names():
    commands = (ROOT / "AGENTS.md").read_text().splitlines()
    makefile = (ROOT / "Makefile").read_text()
    recipe = re.search(r"^gate:\n((?:\t.*\n)+)", makefile, re.MULTILINE).group(1)
    gate = [line.strip() for line in recipe.splitlines()]
    assert len(gate) == 3 and set(gate) <= set(commands)


@pytest.mark.docker
def test_docker_engine_answers():
    subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"], check=True)
