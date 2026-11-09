import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import weaken
from cli_rig import Rig

from hostbox.cli.template import image
from hostbox.client.client import Client
from hostbox.dirs import NAMES
from hostbox.isolation.lab import Lab
from hostbox.runtime import microvm_net as net
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.runtime.firecracker import FirecrackerRuntime
from hostbox.store.store import Store

WEAKEN = Path(__file__).with_name("weaken.py")
POOL = os.environ.get("HOSTBOX_ISOLATION_POOL")
GUEST_ROOT = "/usr/local/bin/guest-root"
RUNTIMES = {
    "docker": pytest.param("docker", marks=pytest.mark.isolation, id="docker"),
    "firecracker": pytest.param("firecracker", marks=pytest.mark.kvm, id="firecracker"),
}
ALONE = {"firecracker": {"crowd": 0}}
CONFIG = """
{pool}
[pool]
max_instances = 16
mem_budget_mib = 8192
vcpu_budget = 16
"""


def docker(*argv):
    return subprocess.run(["docker", *argv], capture_output=True, text=True).stdout


def pytest_generate_tests(metafunc):
    if "runtime" in metafunc.fixturenames:
        mark = metafunc.definition.get_closest_marker("runs_on")
        names = mark.args if mark else RUNTIMES
        cases = [RUNTIMES[name] for name in names]
        metafunc.parametrize("runtime", cases, indirect=True, scope="module")


class IsolationRig(Rig):
    def __init__(self, home, weakening, **given):
        super().__init__(home, DOCKER_SOCKET=find_docker_socket(), **given)
        self.weakening = weakening

    def launch(self, *argv):
        return [sys.executable, str(WEAKEN), self.weakening, *argv]

    def lab(self, template, **options):
        token = (self.home / ".hostbox/token").read_text()
        return Lab(Client(self.url, token), template, **options)

    def clean(self):
        self.stop()
        store = Store(self.home / ".hostbox/hostbox.sqlite3")
        if self.given.get("HOSTBOX_DATA_DIR"):
            left = FirecrackerRuntime(store.meta.install_id, self.home / ".hostbox")
            for vm in left._vms():
                left._reclaim(vm)
            return
        labelled = f"label=hostbox.install={store.meta.install_id}"
        containers = docker("ps", "-aq", "--filter", labelled).split()
        volumes = docker("volume", "ls", "-q", "--filter", labelled).split()
        if containers:
            docker("rm", "-f", *containers)
        if volumes:
            docker("volume", "rm", *volumes)
        if networks := docker("network", "ls", "-q", "--filter", labelled).split():
            docker("network", "rm", *networks)
        if weaken.can_load_firewall():
            weaken.load_firewall()


def started(home, weakening, runtime, template, **given):
    data = home / ".hostbox"
    data.mkdir()
    pool = f'disk_pool = "{POOL}"\ncgroup_parent = "hostbox.slice"' if POOL else ""
    if runtime == "docker":
        (data / "config.toml").write_text(CONFIG.format(pool=pool))
        return IsolationRig(home, weakening, **given).up("--runtime", runtime)
    (data / "config.toml").write_text(CONFIG.format(pool=""))
    shutil.copytree(template[1], data / "templates", copy_function=os.link)
    given = dict.fromkeys(NAMES, str(data)) | {"HOSTBOX_TEST_PYTHON": net.PYTHON}
    return IsolationRig(home, weakening, **given).up("--runtime", runtime)


def with_guest_root(rootfs):
    """A setuid shell stands in for a guest that has taken root."""
    shell = rootfs.with_name("guest-root")
    steps = (
        f"dump /usr/bin/bash {shell}\ncd /usr/local/bin\nwrite {shell} guest-root\n"
        "sif guest-root uid 0\nsif guest-root gid 0\nsif guest-root mode 0104755\n"
    )
    subprocess.run(
        ["debugfs", "-w", "-f", "-", str(rootfs)], input=steps, text=True, check=True,
        capture_output=True,
    )  # fmt: skip
    shell.unlink()


METADATA = """
ip netns add hostbox-imds
ip link add hbimds0 type veth peer name hbimds1 netns hostbox-imds
ip addr add 169.254.169.1/24 dev hbimds0
ip link set hbimds0 up
ip -n hostbox-imds addr add 169.254.169.254/24 dev hbimds1
ip -n hostbox-imds link set hbimds1 up
ip -n hostbox-imds route add 10.201.0.0/16 via 169.254.169.1
"""
DOCKER_FORWARD = """
if iptables -nL DOCKER-USER >/dev/null 2>&1; then
    iptables {verb} DOCKER-USER -i hostbox-p+ -j ACCEPT
    iptables {verb} DOCKER-USER -o hostbox-p+ -j ACCEPT
fi
"""


@pytest.fixture(scope="session")
def metadata_service():
    """A stand-in for a cloud's metadata service, routed from the host as one is.
    Docker's own forward policy would drop a microVM proxy namespace's route out
    on a host that runs both, so the stand-in opens it for the session."""
    opened = METADATA + DOCKER_FORWARD.format(verb="-I")
    subprocess.run(["sh", "-ec", opened], check=True)
    argv = ["ip", "netns", "exec", "hostbox-imds", sys.executable, "-m", "http.server"]
    server = subprocess.Popen(
        [*argv, "80", "--bind", "169.254.169.254"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    yield
    server.kill()
    server.wait()
    subprocess.run(["ip", "netns", "del", "hostbox-imds"], check=True)
    subprocess.run(["sh", "-ec", DOCKER_FORWARD.format(verb="-D")], check=True)


@pytest.fixture(scope="module")
def runtime(request):
    return request.param


@pytest.fixture(scope="session")
def microvm_template(firecracker_template, tmp_path_factory):
    source, digest = firecracker_template
    folder = tmp_path_factory.mktemp("isolation-templates")
    made = folder / "isolation-0.ext4"
    shutil.copy(next((source / "templates").glob("base-*.ext4")), made)
    with_guest_root(made)
    found = hashlib.file_digest(made.open("rb"), "sha256").hexdigest()
    made.rename(folder / f"isolation-{found}.ext4")
    shutil.copy(next((source / "templates").glob("vmlinux-*")), folder / "vmlinux-test")
    return "isolation", folder


@pytest.fixture(scope="session")
def docker_template():
    name = f"isolation-{uuid4().hex[:8]}"
    tag = f"hostbox-template-{name}"
    image("base", tag, f"hostbox.template={name}")
    yield name, None
    docker("rmi", tag)


@pytest.fixture(scope="module")
def template(request, runtime):
    name = "docker_template" if runtime == "docker" else "microvm_template"
    return request.getfixturevalue(name)


@pytest.fixture(scope="module")
def unweakened(tmp_path_factory, runtime, template):
    rig = started(tmp_path_factory.mktemp("isolation"), "nothing", runtime, template)
    yield rig
    rig.clean()


@pytest.fixture
def lab(unweakened, runtime, template):
    made = unweakened.lab(template[0], **options(unweakened, runtime))
    yield made
    made.clean()


@pytest.fixture
def weakened(tmp_path, runtime, template):
    if os.environ.get("HOSTBOX_ISOLATION_CONTROLS") != "1":
        pytest.skip("a control does deliberate harm: set HOSTBOX_ISOLATION_CONTROLS=1")
    rigs = []

    def lab_without(weakening):
        rigs.append(started(tmp_path, weakening, runtime, template))
        given = options(rigs[-1], runtime)
        return rigs[-1].lab(template[0], **given | ALONE.get(runtime, {}))

    yield lab_without
    for rig in rigs:
        rig.clean()


def options(rig, runtime):
    given = json.loads(os.environ.get("HOSTBOX_ISOLATION_LAB", "{}"))
    if runtime == "firecracker":
        given |= {"data": rig.home / ".hostbox", "guest_root": GUEST_ROOT}
    return given
