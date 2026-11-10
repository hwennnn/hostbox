import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

import pytest

from hostbox.cli.template import build, export
from hostbox.runtime import microvm_net, uid_claims
from hostbox.runtime.fake import FaultPlan
from hostbox.runtime.firecracker import SLICE, FirecrackerRuntime


class FirecrackerUnderTest(FirecrackerRuntime):
    def __init__(self, install_id, root, digest):
        super().__init__(install_id, root)
        self.digest, self.faults = digest, FaultPlan()

    def _reached(self, step):
        self.faults.reach(step)

    def lose_every_instance(self):
        for vm in self._vms():
            self._reclaim(vm)


class FirecrackerRun:
    # Five microVMs booting at once wrote their first output within 4.2 s.
    guest_write_seconds = 10

    def __init__(self, root, digest):
        self.root, self.digest, self.run = root, digest, uuid4().hex[:8]
        self.made = {}

    def __call__(self, name="ours"):
        install_id = f"{name}-{self.run}"
        made = FirecrackerUnderTest(install_id, self.root, self.digest)
        self.made.setdefault(install_id, made)
        return made

    def clean(self):
        for runtime in self.made.values():
            runtime.lose_every_instance()
            shutil.rmtree(self.root / "installs" / runtime.install_id)
        assert not [path for path in SLICE.iterdir() if path.name.isdigit()]
        assert not list((self.root / "jail" / "firecracker").iterdir())
        assert not list(Path("/var/run/netns").glob("hostbox-*"))
        assert not list(uid_claims.CLAIMS.glob("*"))


@pytest.fixture(scope="session")
def proxy_python():
    """An interpreter the proxy's uid can run, outside a home folder and its /tmp."""
    folder = Path(tempfile.mkdtemp(prefix="hostbox-python-", dir="/var/tmp"))
    folder.chmod(0o755)
    shutil.copytree(sys.base_prefix, folder / "python", symlinks=True)
    microvm_net.PYTHON = str(folder / "python/bin/python3")
    yield microvm_net.PYTHON
    shutil.rmtree(folder)


@pytest.fixture(scope="session")
def firecracker_template(tmp_path_factory, proxy_python):
    SLICE.mkdir(exist_ok=True)
    (SLICE / "cgroup.subtree_control").write_text("+memory +pids +cpu")
    root = tmp_path_factory.mktemp("fc")
    templates = root / "templates"
    templates.mkdir()
    build("base")
    rootfs = root / "rootfs"
    export("base", Path(os.environ["HOSTBOX_AGENT"]), rootfs)
    hexdigest = hashlib.file_digest(rootfs.open("rb"), "sha256").hexdigest()
    rootfs.rename(templates / f"base-{hexdigest}.ext4")
    shutil.copy(os.environ["HOSTBOX_KERNEL"], templates / "vmlinux-test")
    return root, f"sha256:{hexdigest}"


@pytest.fixture
def firecracker_runtimes(firecracker_template):
    run = FirecrackerRun(*firecracker_template)
    yield run
    run.clean()
