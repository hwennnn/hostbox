import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
import weaken
from cli_rig import Rig
from tally import *  # noqa: F403 - the suite's last line
from tidy import (
    docker,
    forget_claims,
    forget_install,
    forget_netns,
    forget_template,
    forget_volumes,
    make_claims,
    netns_found,
    pause_service,
    recover,
    stop_rig,
)

from hostbox.cli.template import image
from hostbox.client.client import Client
from hostbox.dirs import INSTALL, NAMES
from hostbox.isolation.lab import Lab
from hostbox.runtime import microvm_net as net
from hostbox.runtime.docker_socket import find_docker_socket
from hostbox.runtime.firecracker import FirecrackerRuntime
from hostbox.store.store import Store

WEAKEN = Path(__file__).with_name("weaken.py")
POOL = os.environ.get("HOSTBOX_ISOLATION_POOL")
INSTALLED = os.environ.get("HOSTBOX_ISOLATION_INSTALLED") == "1"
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


def pytest_generate_tests(metafunc):
    if "runtime" in metafunc.fixturenames:
        mark = metafunc.definition.get_closest_marker("runs_on")
        names = mark.args if mark else RUNTIMES
        cases = [RUNTIMES[name] for name in names]
        metafunc.parametrize("runtime", cases, indirect=True, scope="module")


class IsolationRig(Rig):
    def __init__(self, home, weakening, runtime, **given):
        super().__init__(home, DOCKER_SOCKET=find_docker_socket(), **given)
        self.weakening, self.runtime = weakening, runtime
        self.data = home / ".hostbox"
        self.firewall = weaken.can_load_firewall()

    def launch(self, *argv):
        return [sys.executable, str(WEAKEN), self.weakening, *argv]

    def lab(self, template, **options):
        token = (self.home / ".hostbox/token").read_text()
        return Lab(Client(self.url, token), template, **options)

    def clean(self, original=None):
        recover([self.clear], self.restore, original=original)

    def restore(self):
        if self.firewall:
            weaken.load_firewall()

    def clear(self):
        stop_rig(self)
        store = Store(self.home / ".hostbox/hostbox.sqlite3")
        if self.runtime == "firecracker":
            left = FirecrackerRuntime(store.meta.install_id, self.home / ".hostbox")
            for vm in left._vms():
                left._reclaim(vm)
            return
        forget_install(store.meta.install_id, docker)


class Installed:
    """The hostboxd the installer laid down, reached as its owner, never weakened."""

    data = INSTALL.data

    def lab(self, template, **options):
        return Lab(Client.from_env(), template, **options)

    def clean(self):
        pass


def started(home, weakening, runtime, template, *, track=None, **given):
    data = home / ".hostbox"
    data.mkdir()
    given = dict.fromkeys(NAMES, str(data)) | given
    pool = f'disk_pool = "{POOL}"\ncgroup_parent = "hostbox.slice"' if POOL else ""
    if runtime == "docker":
        (data / "config.toml").write_text(CONFIG.format(pool=pool))
    else:
        (data / "config.toml").write_text(CONFIG.format(pool=""))
        shutil.copytree(template[1], data / "templates", copy_function=os.link)
        given = {"HOSTBOX_TEST_PYTHON": net.PYTHON} | given
    rig = IsolationRig(home, weakening, runtime, **given)
    if track is not None:
        track.append(rig)
        return rig.up("--runtime", runtime)
    try:
        return rig.up("--runtime", runtime)
    except BaseException as error:
        rig.clean(original=error)
        raise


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


@pytest.fixture(scope="session")
def metadata_service():
    """A stand-in for a cloud's metadata service, routed from the host as one is."""
    found = netns_found()
    subprocess.run(["sh", "-ec", METADATA], check=True)
    argv = ["ip", "netns", "exec", "hostbox-imds", sys.executable, "-m", "http.server"]
    server = subprocess.Popen(
        [*argv, "80", "--bind", "169.254.169.254"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )  # fmt: skip
    yield
    server.kill()
    server.wait()
    subprocess.run(["ip", "netns", "del", "hostbox-imds"], check=True)
    forget_netns(found)


@pytest.fixture(scope="session")
def host_listener():
    """A port on every host address, so the proxy's connect succeeds unless dropped."""
    with socket.create_server(("0.0.0.0", 0)) as listener:
        yield listener.getsockname()[1]


@pytest.fixture(scope="module")
def runtime(request):
    """On Docker each hostboxd claims its guests' uids where every other on the host
    can see it, in a folder the suite makes when no hostbox has."""
    made = request.param == "docker" and not INSTALLED and make_claims()
    yield request.param
    if made:
        forget_claims()


@pytest.fixture(scope="session")
def microvm_template(request, tmp_path_factory):
    """From the installed base template, when the suite runs against an install."""
    if INSTALLED:
        source = INSTALL.data
        request.getfixturevalue("proxy_python")
    else:
        source = request.getfixturevalue("firecracker_template")[0]
    folder = tmp_path_factory.mktemp("isolation-templates")
    made = folder / "isolation-0.ext4"
    shutil.copy(next((source / "templates").glob("base-*.ext4")), made)
    with_guest_root(made)
    found = hashlib.file_digest(made.open("rb"), "sha256").hexdigest()
    made.rename(folder / f"isolation-{found}.ext4")
    shutil.copy(next((source / "templates").glob("vmlinux-*")), folder / "vmlinux-test")
    added = INSTALL.data / "templates" / f"isolation-{found}.ext4"
    if INSTALLED:
        shutil.copy(folder / added.name, added.with_suffix(".new"))
        added.with_suffix(".new").rename(added)
    yield "isolation", folder
    if INSTALLED:
        added.unlink()


@pytest.fixture(scope="session")
def docker_template():
    name = f"isolation-{uuid4().hex[:8]}"
    tag = f"hostbox-template-{name}"
    image("base", tag, f"hostbox.template={name}")
    yield name, None
    forget_template(name, tag)


@pytest.fixture(scope="session")
def declared_template(docker_template, tmp_path_factory):
    """The suite's template, with a volume its image declares."""
    name = f"{docker_template[0]}-spill"
    file = tmp_path_factory.mktemp("spill") / "Dockerfile"
    file.write_text(
        f"FROM hostbox-template-{docker_template[0]}\n"
        "RUN install -d -m 1777 /spill\nVOLUME /spill\n"
    )
    image("base", f"hostbox-template-{name}", f"hostbox.template={name}", file)
    yield name
    forget_template(name, f"hostbox-template-{name}")


@pytest.fixture
def spill(declared_template):
    """Puts a lab on the template that declares /spill. Named first, it ends after the
    lab, and then removes each volume the engine made for the lab's machines."""
    labs = []

    def on(lab):
        lab.template = declared_template
        labs.append(lab)
        return lab

    yield on
    forget_volumes([name for lab in labs for name in lab.caused])


@pytest.fixture(scope="module")
def template(request, runtime):
    name = "docker_template" if runtime == "docker" else "microvm_template"
    return request.getfixturevalue(name)


@pytest.fixture(scope="module")
def unweakened(tmp_path_factory, runtime, template):
    if INSTALLED:
        yield Installed()
        return
    rig = started(tmp_path_factory.mktemp("isolation"), "nothing", runtime, template)
    yield rig
    rig.clean()


@pytest.fixture
def lab(unweakened, runtime, template):
    made = unweakened.lab(template[0], **options(unweakened, runtime))
    yield made
    made.clean()


NO_CONTROLS = "a control does deliberate harm: set HOSTBOX_ISOLATION_CONTROLS=1"


@pytest.fixture(scope="module")
def controls(tmp_path_factory, runtime, template):
    """Each control run at most once, on a hostboxd of its own, so that a contained
    test that needs its control's harm and the control's own test share one result."""
    done = {}

    def control(weakening, judge):
        if os.environ.get("HOSTBOX_ISOLATION_CONTROLS") != "1":
            done.setdefault(weakening, ("unshown", NO_CONTROLS))
        if weakening in done:
            return done[weakening]
        rig = started(tmp_path_factory.mktemp(weakening), weakening, runtime, template)
        original = None
        try:
            lab = rig.lab(template[0], **options(rig, runtime) | ALONE.get(runtime, {}))
            done[weakening] = judge(lab)
        except Exception as why:  # noqa: BLE001 - both tests report it
            original = why
            done[weakening] = ("did not run", f"the control did not run: {why!r}")
        finally:
            rig.clean(original=original)
        return done[weakening]

    return control


def manage(action):
    show = ["show", "--property=ActiveState", "--value"]
    args = show if action == "state" else [action]
    result = subprocess.run(
        ["systemctl", *args, "hostboxd"], check=True, capture_output=True,
        text=True, timeout=90,
    )
    return result.stdout.strip()


@pytest.fixture
def weakened(tmp_path, runtime, template):
    if os.environ.get("HOSTBOX_ISOLATION_CONTROLS") != "1":
        pytest.skip(NO_CONTROLS)
    rigs, restart = [], None
    firewall = weaken.can_load_firewall()

    def lab_without(weakening):
        nonlocal restart
        if INSTALLED and weakening in weaken.FIREWALL_RULES and not restart:
            if not firewall:
                raise RuntimeError("cannot restore the firewall on this host")
            restart = pause_service(manage)
        rig = started(tmp_path, weakening, runtime, template, track=rigs)
        given = options(rig, runtime)
        return rig.lab(template[0], **given | ALONE.get(runtime, {}))

    def restore():
        if firewall and (rigs or restart):
            weaken.load_firewall()

    try:
        yield lab_without
    finally:
        recover([rig.clear for rig in rigs], restore, restart)


def options(rig, runtime):
    given = json.loads(os.environ.get("HOSTBOX_ISOLATION_LAB", "{}"))
    if runtime == "firecracker":
        given |= {"data": rig.data, "guest_root": GUEST_ROOT}
    return given
