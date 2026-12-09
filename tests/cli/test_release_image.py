"""A release's images are built under names only that build uses, saved under the
name an install loads, and removed, so no tag the engine had moves, however it ends."""

import io
import json
import subprocess
import tarfile

import pytest
from test_build_leftovers import Killed, killing
from test_template_build import GOOD, FakeDocker

from hostbox.cli import release, template

HELD = {
    "hostbox-template-base:latest": "sha256:" + "1" * 64,
    "hostbox-export-tools:latest": "sha256:" + "2" * 64,
}
NAMED = {"manifest.json", "repositories", "index.json"}


class SavingDocker(FakeDocker):
    def __call__(self, *argv, text=True, step=None):
        if argv[0] == "save":  # as `docker save` lays an image out, under its ref
            ref, image = argv[-1], self.tags[argv[-1]][7:]
            repo, tag = ref.rsplit(":", 1)
            said = {"io.containerd.image.name": f"docker.io/library/{ref}"}
            said["org.opencontainers.image.ref.name"] = tag
            files = {
                "manifest.json": [{"RepoTags": [ref]}],
                "repositories": {repo: {tag: image}},
                "index.json": {"manifests": [{"annotations": said}]},
                f"blobs/sha256/{image}": {},
            }
            with tarfile.open(argv[argv.index("-o") + 1], "w") as archive:
                for name, value in files.items():
                    data, member = json.dumps(value).encode(), tarfile.TarInfo(name)
                    member.size, member.mtime, member.uid = len(data), 1700000000, 1000
                    archive.addfile(member, io.BytesIO(data))
        return super().__call__(*argv, text=text)


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("HOSTBOX_DATA_DIR", str(tmp_path / "data"))
    docker = SavingDocker(GOOD)
    docker.tags |= HELD
    monkeypatch.setattr(template, "docker", docker)
    exported = []
    monkeypatch.setattr(template, "export", lambda *a: exported.append(a))
    checked = docker.checked = []  # a real archive's ids: tests/host/test_image_store
    monkeypatch.setattr(release, "held_ids", lambda *a, **k: checked.append((a, k)))
    (folder := tmp_path / "templates").mkdir()
    return docker, folder, exported


def left(docker, tmp_path):
    return docker.tags, docker.containers, list((tmp_path / "data/builds").iterdir())


def test_the_release_moves_no_tag_and_leaves_nothing(engine, tmp_path):
    docker, folder, exported = engine
    version = release.released(folder, tmp_path / "agent")
    assert left(docker, tmp_path) == (HELD, {}, [])
    assert not [c for c in docker.calls if c[0] == "tag"]
    built = [c[c.index("-t") + 1].split(":") for c in docker.calls if c[0] == "build"]
    [(_, _, _, helper, ref, run)] = exported
    assert built == [["hostbox-candidate-base", run], ["hostbox-export-tools", run]]
    assert helper.startswith("sha256:") and ref == f"hostbox-candidate-base:{run}"
    with tarfile.open(folder / "base.tar") as t:
        members = t.getmembers()
        read = {m.name: json.load(t.extractfile(m)) for m in members if m.name in NAMED}
    image = read["repositories"]["hostbox-template-base"]["latest"]
    assert version == image[:12]
    assert docker.checked[0] == ((folder / "base.tar", version), {"whole": True})
    assert read["manifest.json"][0]["RepoTags"] == ["hostbox-template-base:latest"]
    assert read["index.json"]["manifests"][0]["annotations"] == {
        "io.containerd.image.name": "docker.io/library/hostbox-template-base:latest",
        "org.opencontainers.image.ref.name": "latest",
    }
    assert [m.name for m in members] == sorted(m.name for m in members)
    assert {(m.mtime, m.uid, m.uname) for m in members} == {(0, 0, "")}
    first = (folder / "base.tar").read_bytes()
    release.released(folder)
    assert (folder / "base.tar").read_bytes() == first  # one image, one tar


def test_a_failed_save_removes_what_the_build_made(engine, tmp_path, monkeypatch):
    docker, folder, _ = engine

    def failing(*argv, text=True, step=None):
        if argv[0] == "save":
            raise subprocess.CalledProcessError(1, argv, "", "no space left on device")
        return docker(*argv, text=text)

    monkeypatch.setattr(template, "docker", failing)
    assert release.main([str(folder)]) == 1
    assert left(docker, tmp_path) == (HELD, {}, []) and not list(folder.iterdir())


@pytest.mark.parametrize("at", range(12))  # each Docker call, in order
def test_a_killed_release_is_cleaned_by_the_next(engine, tmp_path, monkeypatch, at):
    docker, folder, _ = engine
    monkeypatch.setattr(template, "docker", killing(docker, at, tmp_path / "data"))
    with pytest.raises(Killed):
        release.released(folder, tmp_path / "agent")
    monkeypatch.setattr(template, "docker", docker)
    release.released(folder, tmp_path / "agent")
    assert left(docker, tmp_path) == (HELD, {}, [])
