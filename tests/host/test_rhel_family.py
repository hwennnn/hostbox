"""On the RHEL family the installer installs with dnf, stops before any change where
no engine answers and Docker's repository is not agreed to, and leaves `sudo hostbox`
working where sudo's secure_path leaves out /usr/local/bin."""

from dataclasses import replace
from pathlib import Path

import pytest
from install_fakes import FACTS, Machine, release_at
from test_checks import READY, row

from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.checks import Verdict
from hostbox.host.install import Options
from hostbox.host.plan import Refused
from hostbox.host.probe import probe

ROCKY = replace(FACTS, distribution="rocky 9.9", docker_version="", docker_engine=False)
RHEL_SUDO = "/sbin:/bin:/usr/sbin:/usr/bin"
UBUNTU_SUDO = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:/snap/bin"
SENT = (
    "rocky 9.9 packages no Docker Engine, and none is installed: install docker-ce "
    "from Docker's repository, as https://docs.docker.com/engine/install/rhel/ says, "
    "then run this again"
)
DOCKER = "Docker version 29.10.1, build 0aedba5\n"
PODMAN = "podman version 5.4.0\n"  # podman-docker's /usr/bin/docker
UNIT = "systemctl show --property=LoadState --value docker.service"
ASK = "docker version --format {{.Server.Version}}"
START = ("systemctl", "enable", "--now", "docker")


class Rocky(Machine):
    def __init__(self, root, missing=(), sudo_path=RHEL_SUDO):
        super().__init__(root)
        self.missing, self.sudo_path = set(missing), sudo_path

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        if argv[0] in self.missing and argv[1:] in (("--version",), ("-V",)):
            self.calls.append(argv)
            raise Failed(f"{argv[0]}: not found")
        if argv == ("sudo", "-n", "printenv", "PATH"):
            self.calls.append(argv)
            if self.sudo_path is None:
                raise Failed("sudo: not found")
            return f"{self.sudo_path}\n"
        return super().__call__(argv)


def probed(root, client, unit, asked):
    answers = {"docker --version": client, UNIT: f"{unit}\n", ASK: f"{asked}\n"}
    run = lambda argv: answers.get(" ".join(argv), "")  # noqa: E731
    return probe(root, run, 1, ("127.0.0.1", 1))


def boxed(machine, monkeypatch):
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    return Box(root=machine.root, run=machine, ready=lambda: None, gid=machine.gid)


def managers(machine):
    return [c for c in machine.changing() if c[0] in ("apt-get", "dnf", "useradd")]


def test_rocky_with_no_engine_is_sent_to_dockers_repository_before_any_change(
    tmp_path, release, monkeypatch
):
    machine = Rocky(tmp_path, missing=("docker", "nft"))
    with pytest.raises(Refused) as refused:
        host.install(boxed(machine, monkeypatch), release, ROCKY)
    assert str(refused.value) == SENT
    assert not managers(machine)
    assert not (machine.root / "etc/hostbox").exists()


@pytest.mark.parametrize("client, asked", [(DOCKER, ""), (PODMAN, "5.4.0")])
def test_rocky_with_a_docker_command_but_no_engine_stops_before_any_change(
    tmp_path, release, monkeypatch, client, asked
):
    found = probed(tmp_path, client, "not-found", asked)
    assert (found.docker_engine, found.docker_version) == (False, "")
    machine = Rocky(tmp_path, missing=("nft",))
    rocky = replace(ROCKY, docker_engine=found.docker_engine)
    with pytest.raises(Refused) as refused:
        host.install(boxed(machine, monkeypatch), release, rocky)
    assert str(refused.value) == SENT
    assert not managers(machine)
    assert START not in machine.calls
    assert not (machine.root / "etc/hostbox").exists()


def test_rocky_with_docker_ce_stopped_starts_it_and_installs(
    tmp_path, release, monkeypatch
):
    assert probed(tmp_path, DOCKER, "loaded", "").docker_engine
    machine = Rocky(tmp_path)
    rocky = replace(ROCKY, docker_engine=True)
    host.install(boxed(machine, monkeypatch), release, rocky)
    assert START in machine.calls


def test_rocky_with_docker_ce_installs_what_is_missing_with_dnf(
    tmp_path, release, monkeypatch
):
    machine = Rocky(tmp_path, missing=("nft",))
    rocky = replace(ROCKY, docker_version="29.10.1")
    host.install(boxed(machine, monkeypatch), release, rocky)
    assert managers(machine)[0] == ("dnf", "install", "-y", "nftables")
    assert not [call for call in machine.calls if call[0] == "apt-get"]


def test_doctor_on_rocky_with_no_engine_says_the_installer_installs_one():
    found = row(replace(READY, distribution="rocky 9.9", docker_version=""), "Docker")
    assert found.verdict is Verdict.WARN
    assert found.said == "no engine answers; the installer installs one if needed"


def test_an_unknown_system_missing_a_package_stops_before_any_change(
    tmp_path, release, monkeypatch
):
    machine = Rocky(tmp_path, missing=("nft", "apt-get"))
    other = replace(FACTS, distribution="arch", docker_version="29.10.1")
    with pytest.raises(Refused) as refused:
        host.install(boxed(machine, monkeypatch), release, other, Options(force=True))
    assert str(refused.value) == (
        "nftables is not installed, and the installer installs packages only with "
        "apt-get or dnf: install it, then run this again"
    )
    assert not managers(machine)
    assert not (machine.root / "etc/hostbox").exists()


def test_an_unknown_system_with_apt_get_installs_as_debian_does(
    tmp_path, release, monkeypatch
):
    machine = Rocky(tmp_path, missing=("docker",))
    mint = replace(ROCKY, distribution="linuxmint 22")
    host.install(boxed(machine, monkeypatch), release, mint, Options(force=True))
    assert ("apt-get", "install", "-y", "--no-remove", "docker.io") in machine.calls


def test_sudo_finds_hostbox_where_its_path_leaves_out_usr_local_bin(
    tmp_path, release, monkeypatch
):
    machine = Rocky(tmp_path)
    box = boxed(machine, monkeypatch)
    host.install(box, release, replace(ROCKY, docker_version="29.10.1"))
    link = machine.root / "usr/bin/hostbox"
    assert link.readlink() == Path("/usr/local/bin/hostbox")
    host.uninstall(box, lambda: None, "host")
    assert not link.is_symlink()


def test_an_upgrade_adds_the_link_an_older_install_lacks(
    tmp_path, release, monkeypatch
):
    machine = Rocky(tmp_path, sudo_path=UBUNTU_SUDO)
    box = boxed(machine, monkeypatch)
    rocky = replace(ROCKY, docker_version="29.10.1")
    host.install(box, release, rocky)
    machine.sudo_path = RHEL_SUDO
    host.install(box, release_at(tmp_path / "newer", version="0.2.0"), rocky)
    assert (machine.root / "usr/bin/hostbox").readlink() == Path(
        "/usr/local/bin/hostbox"
    )


@pytest.mark.parametrize("sudo_path", [UBUNTU_SUDO, None])
def test_no_link_where_sudo_finds_usr_local_bin_or_there_is_no_sudo(
    tmp_path, release, monkeypatch, sudo_path
):
    machine = Rocky(tmp_path, sudo_path=sudo_path)
    host.install(boxed(machine, monkeypatch), release, FACTS)
    assert not (machine.root / "usr/bin/hostbox").is_symlink()


def test_an_owners_usr_bin_hostbox_is_left_alone(tmp_path, release, monkeypatch):
    machine = Rocky(tmp_path)
    theirs = machine.root / "usr/bin/hostbox"
    theirs.parent.mkdir(parents=True)
    theirs.write_text("#!/bin/sh\n")
    box = boxed(machine, monkeypatch)
    host.install(box, release, replace(ROCKY, docker_version="29.10.1"))
    host.uninstall(box, lambda: None, "host")
    assert theirs.read_text() == "#!/bin/sh\n"


SNAP = "systemctl show --property=LoadState --value snap.docker.dockerd.service"
ROOT = "docker info --format {{.DockerRootDir}}"
VERSION = "docker version --format {{.Server.Version}}"
SNAPS = "/var/snap/docker/common/var-lib-docker\n"


@pytest.mark.parametrize(
    ("unit", "version", "root", "engine", "snap"),
    [
        ("not-found", "", "", False, True),  # the snap, stopped
        ("not-found", "29.8.0", SNAPS, False, True),  # the snap, answering
        ("loaded", "29.1.3", "/var/lib/docker\n", True, False),  # snap disabled
        ("loaded", "29.1.3", "/var/lib/docker\n", True, False),  # a unit left after
        ("loaded", "29.1.3", "", True, True),  # an engine that will not say where
    ],
)
def test_the_probe_judges_dockers_snap_by_the_engine_that_answers(
    tmp_path, unit, version, root, engine, snap
):
    answers = {"docker --version": DOCKER, UNIT: f"{unit}\n", SNAP: "loaded\n",
               VERSION: version, ROOT: root}  # fmt: skip
    found = probe(tmp_path, lambda argv: answers.get(" ".join(argv), ""), 1,
                  ("127.0.0.1", 1))  # fmt: skip
    assert (found.docker_engine, found.docker_snap) == (engine, snap)
