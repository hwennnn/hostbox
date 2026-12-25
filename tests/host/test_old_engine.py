"""A Docker install on an engine hostbox cannot speak to stops before it changes
anything, in one sentence that says what would work."""

import re
import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, Machine, release_at, vm_release_at
from test_checks import READY, row

from hostbox.host import boot
from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.checks import Verdict
from hostbox.host.install import Options
from hostbox.host.plan import Refused

DEBIAN_12 = replace(FACTS, docker_version="", distribution="debian 12")
NONE = replace(DEBIAN_12, docker_engine=False)
OLD = "20.10.24+dfsg1"
START = ("systemctl", "enable", "--now", "docker")
ASK = "docker version --format {{.Server.Version}}"
LOOK = "see `systemctl status docker` and `journalctl -u docker`"
DOWN = Failed(f"{ASK} failed: Cannot connect to the Docker daemon")


class Stopped(Machine):
    """A host whose engine answers only once Docker starts, or has no CLI at all."""

    def __init__(self, root, engine=""):
        super().__init__(root)
        self.engine, self.started = engine, False

    def __call__(self, argv):
        said = " ".join(map(str, argv))
        if said == "docker --version" and not self.engine:
            self.calls.append(tuple(argv))
            raise Failed("docker: not found")
        if said == ASK:
            self.calls.append(tuple(argv))
            if self.started and isinstance(self.engine, Failed):
                raise self.engine
            return f"{self.engine}\n" if self.started else ""
        self.started |= tuple(argv) == START
        return super().__call__(argv)


def stopped(machine, engine) -> Box:
    host = Stopped(machine.root, engine)
    return Box(root=host.root, run=host, ready=lambda: None, gid=host.gid), host


def changed(machine) -> list:
    return [call for call in machine.calls if call[0] in ("apt-get", "dnf", "useradd")]


def test_an_engine_older_than_25_is_refused_before_anything_changes(
    box, machine, release
):
    old = replace(FACTS, docker_version="20.10.24+dfsg1")
    with pytest.raises(Refused) as refused:
        host.install(box, release, old)
    assert str(refused.value) == (
        "Docker 20.10.24+dfsg1 is older than 25, the oldest that speaks Engine API "
        "1.44, which hostbox uses: upgrade it, as "
        "https://docs.docker.com/engine/install/ says, then run this again"
    )
    assert not changed(machine)
    assert not (machine.root / "etc/hostbox").exists()


def test_debian_12_with_no_engine_is_sent_to_dockers_repository(machine, release):
    box, machine = stopped(machine, "")
    with pytest.raises(Refused) as refused:
        host.install(box, release, NONE, options=Options(runtime="docker"))
    assert str(refused.value) == (
        "Debian 12's docker.io is Docker 20.10, older than 25, the oldest that "
        "speaks Engine API 1.44, which hostbox uses: install docker-ce from "
        "Docker's apt repository, as https://docs.docker.com/engine/install/debian/ "
        "says, then run this again"
    )
    assert not changed(machine)
    assert not (machine.root / "etc/hostbox").exists()


def test_a_stopped_docker_ce_on_debian_12_is_started_and_installs(machine, release):
    box, machine = stopped(machine, "29.10.1")
    host.install(box, release, DEBIAN_12, options=Options(runtime="docker"))
    assert START in machine.calls
    assert not [call for call in machine.calls if "docker.io" in call]
    assert (machine.root / "etc/hostbox/config.toml").exists()


def test_a_stopped_engine_older_than_25_is_refused_once_it_answers(machine, release):
    box, machine = stopped(machine, OLD)
    with pytest.raises(Refused, match=f"^Docker {re.escape(OLD)} is older than 25"):
        host.install(box, release, DEBIAN_12, options=Options(runtime="docker"))
    assert START in machine.calls
    assert not (machine.root / "etc/hostbox").exists()


@pytest.mark.parametrize(
    "answer, named",
    [
        (DOWN, f"{ASK} failed: Cannot connect to the Docker daemon: {LOOK}"),
        (" ", f"`docker version` named no engine version: {LOOK}"),
        ("garbage", "`docker version` answered 'garbage', not a version: install "
         "a released Docker 25 or newer, as https://docs.docker.com/engine/install/ "
         "says"),
    ],
)  # fmt: skip
def test_a_started_engine_that_does_not_answer_is_refused_before_hostbox_writes(
    machine, release, answer, named
):
    box, machine = stopped(machine, answer)
    with pytest.raises(Refused) as refused:
        host.install(box, release, DEBIAN_12, options=Options(runtime="docker"))
    assert str(refused.value) == (
        f"Docker's engine cannot be judged, since {named}, then run this again"
    )
    assert START in machine.calls
    assert not (machine.root / "etc/hostbox").exists()
    assert "hostbox" not in machine.users
    assert not [call for call in machine.calls if call[:2] == ("docker", "load")]


def test_an_upgrade_whose_engine_does_not_answer_is_refused_before_hostboxd_stops(
    box, machine, release, tmp_path
):
    host.install(box, release, FACTS)
    machine.calls.clear()

    def down(argv):
        if " ".join(map(str, argv)) == ASK:
            machine.calls.append(tuple(argv))
            raise DOWN
        return machine(argv)

    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    stopped_engine = replace(FACTS, docker_version="")
    for upgrade in (host.install, host.upgrade):
        with pytest.raises(Refused, match="^Docker's engine cannot be judged, since "):
            upgrade(replace(box, run=down), newer, stopped_engine)
    assert not machine.changing()
    assert host.installed_version(box) == "0.1.0"


def test_an_upgrade_onto_an_old_engine_is_refused_before_hostboxd_stops(
    box, machine, release, tmp_path
):
    host.install(box, release, FACTS)
    machine.calls.clear()
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    old = replace(FACTS, docker_version=OLD)
    for upgrade in (host.install, host.upgrade):
        with pytest.raises(Refused, match=f"^Docker {re.escape(OLD)} is older than 25"):
            upgrade(box, newer, old)
    assert not machine.changing()
    assert host.installed_version(box) == "0.1.0"


def test_debian_12_with_docker_ce_installs(box, machine, release):
    host.install(box, release, replace(DEBIAN_12, docker_version="29.10.1"))
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert config["runtime"] == "docker"
    assert not [call for call in machine.calls if "docker.io" in call]


def test_a_firecracker_install_needs_no_engine(box, machine, tmp_path, monkeypatch):
    monkeypatch.setattr(boot, "failure", lambda release: None)
    vm_release = vm_release_at(tmp_path / "vm-release")
    for facts in (DEBIAN_12, replace(FACTS, docker_version="20.10.24")):
        host.install(box, vm_release, replace(facts, quota_mount=False))
        config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
        assert config["runtime"] == "firecracker"
    newer = vm_release_at(tmp_path / "newer", "0.2.0")
    host.install(box, newer, replace(FACTS, docker_version=OLD, quota_mount=False))
    assert host.installed_version(box) == "0.2.0"


def test_doctor_says_an_old_engine_cannot_carry_the_docker_runtime():
    found = row(replace(READY, docker_version="20.10.24+dfsg1"), "Docker")
    assert found.verdict is Verdict.WARN
    assert found.said.startswith("the Docker runtime cannot run here: Docker 20.10")
    garbled = row(replace(READY, docker_version="garbage"), "Docker")
    assert garbled.verdict is Verdict.WARN
    assert "`docker version` answered 'garbage', not a version" in garbled.said


CONFINED = (
    "its engine runs confined, where it cannot open hostbox's release under "
    "/opt/hostbox or mount its pool at /var/lib/hostbox, so no machine could start"
)
REMOVE = "remove it with sudo snap remove docker, then run this again"
SNAP = f"Docker's snap answers on /var/run/docker.sock, and {CONFINED}: {REMOVE}"
SNAP_DOWN = (
    f"Docker's snap is installed and does not answer, and started, {CONFINED}; "
    f"another engine beside it would fight it for /var/run/docker.sock: {REMOVE}"
)


def files(root):
    return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize(("answers", "said"), [("29.8.0", SNAP), ("", SNAP_DOWN)])
def test_dockers_snap_is_refused_before_any_change_whether_it_answers_or_not(
    machine, release, answers, said
):
    box, machine = stopped(machine, answers)
    snap = replace(FACTS, docker_version=answers, docker_engine=False, docker_snap=True)
    with pytest.raises(Refused) as refused:
        host.install(box, release, snap, options=Options(runtime="docker"))
    assert str(refused.value) == said
    assert not changed(machine)
    assert not any(call[:2] == ("docker", "load") for call in machine.calls)
    assert not (machine.root / "etc/hostbox").exists()


def test_an_upgrade_onto_dockers_snap_is_refused_with_nothing_changed(
    box, machine, release, tmp_path
):
    host.install(box, release, FACTS)
    machine.calls.clear()
    before = files(machine.root)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    snap = replace(FACTS, docker_version="29.8.0", docker_snap=True)
    for upgrade in (host.install, host.upgrade):
        with pytest.raises(Refused) as refused:
            upgrade(box, newer, snap)
        assert str(refused.value) == SNAP
    assert not machine.changing()
    assert files(machine.root) == before


def test_doctor_says_dockers_snap_cannot_carry_the_docker_runtime():
    found = row(replace(READY, docker_version="29.8.0", docker_snap=True), "Docker")
    assert found.verdict is Verdict.WARN
    assert found.said == f"the Docker runtime cannot run here: {SNAP}"
