"""On a host installed from a release there is no checkout: `hostbox template build`
builds hostbox's own templates from the sources the release carries, checked against
its manifest, and says what works when it has none."""

import hashlib
import json
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
from test_template_build import GOOD, FakeDocker

from hostbox.cli import template
from hostbox.cli.main import main
from hostbox.domain.types import SOURCES

REPO = Path(__file__).parents[2]
PINNED, MOVED = "sha256:" + "a" * 64, "sha256:" + "b" * 64


class SeeingDocker(FakeDocker):
    """Also notes each build's context and parents, on an engine holding this
    release's base and, as `latest`, another."""

    def __init__(self, contents):
        super().__init__(contents)
        self.resolved: list[list[str]] = []  # each build's parents
        self.tags |= {"hostbox-template-base:aaaaaaaaaaaa": PINNED}
        self.tags["hostbox-template-base:latest"] = MOVED

    def __call__(self, *argv, text=True, step=None):
        if argv[0] == "build":
            context = Path(argv[-1])
            self.seen = sorted(p.name for p in context.rglob("*") if p.is_file())
            file = Path(argv[argv.index("-f") + 1]).read_text()
            given = dict(re.findall(r"^ARG (\w+)=(\S+)", file, re.M))
            for i, word in enumerate(argv[:-1]):  # as the engine resolves a FROM
                if word == "--build-arg":
                    given.update([argv[i + 1].split("=", 1)])
            named = re.findall(r"^FROM \$\{?(\w+)\}?|^FROM (\S+)", file, re.M)
            self.parents = [given[arg] if arg else ref for arg, ref in named]
            self.resolved.append(self.parents)
            if "hostbox-template-base" in self.parents:
                if "hostbox-template-base:latest" not in self.tags:
                    said = "pull access denied for hostbox-template-base"
                    raise subprocess.CalledProcessError(1, ("docker", *argv), "", said)
        known = {*self.tags, *self.tags.values()}  # by a tag, or by id
        if argv[:2] == ("image", "inspect") and argv[-1] not in known:
            raise subprocess.CalledProcessError(1, argv, "", "No such image")
        return super().__call__(*argv, text=text)


@pytest.fixture
def release(tmp_path, monkeypatch):
    monkeypatch.delenv("HOSTBOX_TOKEN", raising=False)
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HOME", "/nonexistent")
    folder = tmp_path / "release"
    (folder / "templates/source").mkdir(parents=True)
    sources = {}
    for name in SOURCES:
        tar = folder / f"templates/source/{name}.tar"
        with tarfile.open(tar, "w") as archive:
            archive.add(REPO / "templates" / name, arcname=name)
        digest = hashlib.sha256(tar.read_bytes()).hexdigest()
        sources[name] = {"file": f"templates/source/{name}.tar", "sha256": digest}
    base = {"version": "aaaaaaaaaaaa", "file": "templates/base.tar", "sha256": "0"}
    manifest = {"version": "0.1.0", "templates": {"base": base}, "sources": sources}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    monkeypatch.setattr(template, "RELEASE", folder)
    monkeypatch.setattr(template, "TEMPLATES", tmp_path / "no-checkout")
    docker = SeeingDocker(GOOD)
    monkeypatch.setattr(template, "docker", docker)
    return folder, docker


@pytest.mark.parametrize("name", SOURCES)
def test_an_install_builds_hostboxs_template_on_its_base(release, name, capsys):
    """Not on `latest`, which a checkout or another release may have moved."""
    _, docker = release
    assert main(["template", "build", name]) == 0
    out, err = capsys.readouterr()
    assert docker.tags[f"hostbox-template-{name}:latest"] == out.strip()
    shipped = sorted(p.name for p in (REPO / "templates" / name).iterdir())
    assert docker.seen == shipped
    ours = [p for p in docker.parents if p.startswith("hostbox-template-base")]
    assert ours == ["hostbox-template-base:aaaaaaaaaaaa"]
    assert "on base aaaaaaaaaaaa" in err


@pytest.mark.parametrize("held", [{}, {"hostbox-template-base:aaaaaaaaaaaa": MOVED}])
def test_without_the_releases_base_nothing_is_built(release, held, capsys):
    _, docker = release
    del docker.tags["hostbox-template-base:aaaaaaaaaaaa"]
    docker.tags |= held
    assert main(["template", "build", "dev"]) == 1
    err = capsys.readouterr().err
    assert "aaaaaaaaaaaa" in err and "sudo hostbox template install base" in err
    assert not [call for call in docker.calls if call[0] == "build"]


def test_an_export_with_no_checkout_says_it_needs_one(release, capsys):
    assert main(["template", "export", "dev", "--agent", "a", "-o", "dev.ext4"]) == 1
    assert "needs a checkout of hostbox" in capsys.readouterr().err
    assert not [call for call in release[1].calls if call[0] == "build"]


def test_sources_that_do_not_match_the_manifest_build_nothing(release, capsys):
    folder, docker = release
    with (folder / "templates/source/dev.tar").open("ab") as tar:
        tar.write(b"\0" * 512)
    assert main(["template", "build", "dev"]) == 1
    assert "does not match the release manifest" in capsys.readouterr().err
    assert not [call for call in docker.calls if call[0] == "build"]


def test_base_on_an_install_names_the_command_that_installs_it(release, capsys):
    assert main(["template", "build", "base"]) == 1
    err = capsys.readouterr().err
    assert "sudo hostbox template install base" in err
    assert not release[1].calls


def test_a_template_with_no_sources_names_the_dockerfile_way(release, capsys):
    assert main(["template", "build", "shop"]) == 1
    err = capsys.readouterr().err
    assert "--dockerfile PATH" in err and "not found" not in err
    assert not release[1].calls


def test_a_host_without_docker_says_so_and_what_works(release, monkeypatch, capsys):
    def no_docker(*argv, text=True, step=None):
        raise FileNotFoundError(2, "No such file or directory", "docker")

    monkeypatch.setattr(template, "docker", no_docker)
    assert main(["template", "build", "dev"]) == 1
    err = capsys.readouterr().err
    assert "needs Docker" in err and "hostbox template export dev" in err
    assert "checkout" in err


@pytest.mark.parametrize("name", SOURCES)
def test_each_carried_template_builds_from_its_own_folder(name):
    """The release carries each folder alone, so a Dockerfile copies nothing else."""
    dockerfile = (REPO / "templates" / name / "Dockerfile").read_text()
    for path in re.findall(r"^COPY (?!--)(.+) \S+$", dockerfile, re.M):
        for part in path.split():
            assert (REPO / "templates" / name / part).is_file(), (name, part)


def test_the_release_carries_the_sources_hostbox_lists():
    script = (REPO / "scripts/release.sh").read_text()
    assert "import SOURCES" in script and '"sources": {' in script


@pytest.mark.parametrize("base", [{}, {"version": "a b"}, {"version": "../x"}])
def test_a_manifest_that_names_no_base_builds_nothing(release, base, capsys):
    folder, docker = release
    manifest = json.loads((folder / "manifest.json").read_text())
    manifest["templates"] = {"base": base}
    (folder / "manifest.json").write_text(json.dumps(manifest))
    assert main(["template", "build", "dev"]) == 1
    assert "names no base" in capsys.readouterr().err
    assert not [call for call in docker.calls if call[0] == "build"]


OWNERS = {
    "named": "ARG HOSTBOX_BASE=hostbox-template-base\nFROM $HOSTBOX_BASE\n",
    "bare": "FROM hostbox-template-base\r\nCOPY note /etc/note\n",
}
RELEASES = "HOSTBOX_BASE=hostbox-template-base:aaaaaaaaaaaa"


def owners(tmp_path, form):
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "Dockerfile").write_bytes(OWNERS[form].encode())
    (mine / "note").write_text("from the owner")
    return mine / "Dockerfile"


def building(docker):
    """The owner's file, its folder, and the build argument the build gave."""
    argv = next(call for call in docker.calls if call[0] == "build")
    arg = argv[argv.index("--build-arg") + 1] if "--build-arg" in argv else None
    return Path(argv[argv.index("-f") + 1]), Path(argv[-1]), arg


@pytest.mark.parametrize(("form", "parent"), [
    ("named", "hostbox-template-base:aaaaaaaaaaaa"), ("bare", "hostbox-template-base"),
])  # fmt: skip
def test_a_docker_install_builds_the_owners_file_as_it_is(release, tmp_path, form,
                                                         parent):  # fmt: skip
    """This release's base reaches the file only through the argument it may name."""
    _, docker = release
    file = owners(tmp_path, form)
    assert main(["template", "build", "mine", "--dockerfile", str(file)]) == 0
    assert building(docker) == (file.resolve(), file.parent.resolve(), RELEASES)
    assert docker.parents == [parent]
    assert file.read_bytes() == OWNERS[form].encode()


def test_steps_on_the_base_the_argument_names_are_the_builds(tmp_path, monkeypatch):
    monkeypatch.setattr(template, "image_id", lambda ref: f"sha256:{ref}")
    file = tmp_path / "Dockerfile"
    file.write_text(OWNERS["named"] + "FROM ${HOSTBOX_BASE} AS b\nFROM b\n")
    release = "hostbox-template-base:aaaaaaaaaaaa"
    assert template.bases(file, release) == {f"sha256:{release}"}
    assert template.bases(file) == {"sha256:hostbox-template-base"}
