"""Where the distribution packages no Docker new enough and none is installed, a
first install adds Docker's own signed repository and installs Docker CE from it,
once the person agrees, and refuses as before when they do not."""

import hashlib
from dataclasses import replace

import pytest
from install_fakes import Machine
from test_old_engine import NONE as DEBIAN_12

from hostbox.host import docker_ce
from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.plan import Refused

KEY = "-----BEGIN PGP PUBLIC KEY BLOCK-----\n\nmQINBFit\n-----END PGP PUBLIC KEY-----\n"
ROCKY = replace(DEBIAN_12, distribution="rocky 9.9")
OURS = ("docker-ce", "docker-ce-cli", "containerd.io")
DEBIAN = "https://docs.docker.com/engine/install/debian/"


class Bare(Machine):
    """A host with no engine and no nft, or no curl, whose curl fetches `key`."""

    def __init__(self, root, key=KEY, missing=("docker", "nft")):
        super().__init__(root)
        self.key, self.missing = key, set(missing)

    def __call__(self, argv):
        if argv[0] in self.missing and argv[1:] in (("--version",), ("-V",)):
            self.calls.append(tuple(argv))
            raise Failed(f"{argv[0]}: not found")
        if argv[0] == "curl" and argv[1] != "--version":
            self.calls.append(tuple(argv))
            return self.key
        return super().__call__(argv)


@pytest.fixture
def bare(tmp_path, monkeypatch):
    digest = hashlib.sha256(KEY.encode()).hexdigest()
    monkeypatch.setattr(docker_ce, "KEYS", {"debian": digest, "rhel": digest})
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)

    def made(**kwargs):
        machine = Bare(tmp_path, **kwargs)
        return Box(root=tmp_path, run=machine, ready=lambda: None, gid=machine.gid)

    return made


def managers(box):
    found = [c for c in box.run.calls if c[0] in ("apt-get", "dnf", "curl")]
    return [c for c in found if c[1:] != ("--version",)]


def test_debian_12_agreed_adds_dockers_apt_repository_and_installs_docker_ce(
    bare, release
):
    box, heard = bare(), []
    host.install(box, release, DEBIAN_12, None, lambda ls: heard.extend(ls) or 1)
    said = "\n".join(heard)
    assert "This host runs other work" not in said
    assert (
        "- Adds Docker's apt repository, /etc/apt/sources.list.d/docker.sources, and "
        "its signing key, /etc/apt/keyrings/docker.asc, and installs docker-ce, "
        f"docker-ce-cli, and containerd.io from it, as {DEBIAN} says." in said
    )
    assert (box.root / "etc/apt/keyrings/docker.asc").read_text() == KEY
    assert (box.root / "etc/apt/sources.list.d/docker.sources").read_text() == (
        f"# Added by hostbox's installer, as {DEBIAN} says.\nTypes: deb\n"
        "URIs: https://download.docker.com/linux/debian\nSuites: bookworm\n"
        "Components: stable\nSigned-By: /etc/apt/keyrings/docker.asc\n"
    )
    assert managers(box) == [
        ("curl", "-fsSL", "--retry", "3", "https://download.docker.com/linux/debian/gpg"),
        ("apt-get", "update"),
        ("apt-get", "install", "-y", "--no-remove", "nftables", *OURS),
    ]
    assert ("systemctl", "enable", "--now", "docker") in box.run.calls
    assert docker_ce.left(box) == (
        "Docker's apt repository and Docker CE, which the install added, stay, since "
        "other work may use the engine now: sudo apt-get purge docker-ce "
        "docker-ce-cli containerd.io && sudo rm /etc/apt/sources.list.d/docker.sources"
        " /etc/apt/keyrings/docker.asc removes them."
    )


def test_rocky_agreed_adds_dockers_rhel_repository_and_installs_with_one_dnf(
    bare, release
):
    box = bare()
    host.install(box, release, ROCKY, None, lambda lines: True)
    key = "/etc/pki/rpm-gpg/RPM-GPG-KEY-docker-ce"
    assert (box.root / key[1:]).read_text() == KEY
    assert (box.root / "etc/yum.repos.d/docker-ce.repo").read_text() == (
        "# Added by hostbox's installer, as "
        "https://docs.docker.com/engine/install/rhel/ says.\n"
        "[docker-ce-stable]\nname=Docker CE Stable - $basearch\n"
        "baseurl=https://download.docker.com/linux/rhel/$releasever/$basearch/stable\n"
        f"enabled=1\ngpgcheck=1\ngpgkey=file://{key}\n"
    )
    assert managers(box)[1:] == [("dnf", "install", "-y", "nftables", *OURS)]


@pytest.mark.parametrize("facts", [DEBIAN_12, ROCKY])
def test_a_no_is_refused_with_the_line_that_says_what_works(bare, release, facts):
    box = bare()
    with pytest.raises(Refused, match=": install docker-ce from Docker's .* says, "):
        host.install(box, release, facts, None, lambda lines: False)
    assert not managers(box) and box.run.changing() == []


def test_a_key_that_is_not_the_one_pinned_installs_nothing(bare, release):
    box = bare(key=KEY.replace("Fit", "Fat"))
    with pytest.raises(Failed, match="^https://download.docker.com/linux/debian/gpg "):
        host.install(box, release, DEBIAN_12, None, lambda lines: True)
    assert [c[0] for c in managers(box)] == ["curl"]
    assert not (box.root / "etc/apt").exists()


PATHS = ["sources.list.d/docker.sources", "keyrings/docker.asc"]


@pytest.mark.parametrize("path", PATHS)
def test_a_repository_file_or_key_hostbox_did_not_write_is_refused_before_any_change(
    bare, release, path
):
    box = bare()
    theirs = box.root / "etc/apt" / path
    theirs.parent.mkdir(parents=True)
    theirs.write_text("Types: deb\n")
    with pytest.raises(Refused) as refused:
        host.install(box, release, DEBIAN_12, None, lambda lines: True)
    assert str(refused.value) == (
        f"{theirs} is there and not hostbox's: install docker-ce from it, as "
        f"{DEBIAN} says, or move it away, then run this again"
    )
    assert not managers(box) and theirs.read_text() == "Types: deb\n"


def test_no_curl_installs_it_first_then_the_repository(bare, release):
    box = bare(missing=("docker", "curl"))
    host.install(box, release, DEBIAN_12, None, lambda lines: True)
    assert [c[:2] for c in managers(box)] == [
        ("apt-get", "update"), ("apt-get", "install"), ("curl", "-fsSL"),
        ("apt-get", "update"), ("apt-get", "install"),
    ]  # fmt: skip
    assert managers(box)[1][-1] == "curl" and managers(box)[-1][-3:] == OURS
