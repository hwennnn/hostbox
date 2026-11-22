import os
import sys
from pathlib import Path

import pytest
from cli_rig import Rig
from test_mac_install import KEY

FAKE_SSH = Path(__file__).parents[1] / "client/fake_ssh.py"


@pytest.fixture
def hostbox(tmp_path, monkeypatch):
    """The rig is also a Mac's virtual machine: the fake ssh tunnels to it."""
    rig = Rig(tmp_path).up()
    (shim := tmp_path / "ssh-bin/ssh").parent.mkdir()
    shim.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_SSH} "$@"\n')
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{shim.parent}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SSH_LOG", str(tmp_path / "ssh.log"))
    monkeypatch.setenv("FAKE_SSH_URL", rig.url)
    monkeypatch.setenv("FAKE_LIMA_KEY", KEY)
    yield rig
    rig.stop()
