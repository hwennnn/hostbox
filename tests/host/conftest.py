import pytest
from install_fakes import Machine, release_at

from hostbox.host.box import Box


@pytest.fixture
def machine(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    return Machine(root)


@pytest.fixture
def box(machine, monkeypatch):
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    return Box(root=machine.root, run=machine, ready=lambda: None, gid=machine.gid)


@pytest.fixture
def release(tmp_path):
    return release_at(tmp_path / "release")
