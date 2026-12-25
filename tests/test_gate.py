import re
import subprocess
from pathlib import Path

import pytest
from docker_rig import refuse_an_install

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


class Item:
    def __init__(self, *names):
        self.names = names

    def iter_markers(self):
        return (getattr(pytest.mark, name).mark for name in self.names)


@pytest.mark.parametrize("left", ["etc/hostbox", "var/lib/hostbox", "opt/hostbox"])
def test_docker_tests_refuse_a_host_with_hostbox_installed(tmp_path, left):
    (tmp_path / left).mkdir(parents=True)
    with pytest.raises(pytest.UsageError) as refused:
        refuse_an_install([Item(), Item("docker")], tmp_path)
    said = str(refused.value)
    assert f"/{left} exists" in said and "host with no hostbox" in said
    refuse_an_install([Item(), Item("isolation"), Item("kvm")], tmp_path)


def test_docker_tests_run_where_nothing_is_installed(tmp_path):
    (tmp_path / "etc" / "hostbox-probe.py").parent.mkdir()
    refuse_an_install([Item("docker")], tmp_path)
