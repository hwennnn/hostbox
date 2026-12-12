"""The Firecracker runtime with each host step stubbed, for every test here."""

import pytest
from test_microvm_net import runtime, wires  # noqa: F401

from hostbox.runtime import userfault


@pytest.fixture(autouse=True)
def mapped(tmp_path, monkeypatch):
    """A resume maps its image, as on a host with no /dev/userfaultfd."""
    monkeypatch.setattr(userfault, "DEVICE", tmp_path / "userfaultfd")
