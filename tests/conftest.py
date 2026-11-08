import pytest
from docker_rig import docker_runtimes
from firecracker_rig import firecracker_runtimes, firecracker_template

from hostbox.runtime import uid_claims

__all__ = ["docker_runtimes", "firecracker_runtimes", "firecracker_template"]


@pytest.fixture(autouse=True)
def no_host_claims(request, tmp_path, monkeypatch):
    if "kvm" not in request.keywords:
        monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "no-run-folder" / "uids")
