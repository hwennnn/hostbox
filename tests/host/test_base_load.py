"""A Firecracker build loads the release's `base` under its version tag alone, from a
copy of the archive streamed to the engine, so `hostbox-template-base:latest` never
moves, and a build killed during the load cannot leave it moved."""

import io
import json
import tarfile

import pytest

from hostbox.host import release
from hostbox.host.box import Failed

LATEST, VERSION = "hostbox-template-base:latest", "hostbox-template-base:aaaaaaaaaaaa"
SAVED = {  # as the release carries it: `docker save` on the containerd store, retagged
    "index.json": {"manifests": [{"annotations": {
        "io.containerd.image.name": f"docker.io/library/{LATEST}",
        "org.opencontainers.image.ref.name": "latest",
    }}]},
    "manifest.json": [{"Config": "blobs/sha256/c", "RepoTags": [LATEST]}],
    "repositories": {"hostbox-template-base": {"latest": "l"}},
}  # fmt: skip


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A `docker` that keeps its arguments and what it reads on stdin."""
    (bin := tmp_path / "bin").mkdir()
    (docker := bin / "docker").write_text(
        '#!/bin/sh\necho "$@" > "$0.argv"\ncat > "$0.tar"\n'
        '[ -z "$FAIL" ] || { echo "$FAIL" >&2; exit 1; }\n'
    )
    docker.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin}:/usr/bin:/bin")
    monkeypatch.delenv("FAIL", raising=False)
    source = tmp_path / "base.tar"
    with tarfile.open(source, "w") as archive:
        files = {name: json.dumps(said).encode() for name, said in SAVED.items()}
        for name, data in (files | {"blobs/sha256/l": b"the layer"}).items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    return docker, source


def test_the_load_names_the_version_alone(engine):
    docker, source = engine
    release.load_as(source, VERSION)
    assert docker.with_suffix(".argv").read_text() == "load\n"
    with tarfile.open(docker.with_suffix(".tar")) as read:
        found = {m.name: read.extractfile(m).read() for m in read.getmembers()}
    assert json.loads(found["manifest.json"])[0]["RepoTags"] == [VERSION]
    assert json.loads(found["index.json"])["manifests"][0]["annotations"] == {
        "io.containerd.image.name": f"docker.io/library/{VERSION}",
        "org.opencontainers.image.ref.name": "aaaaaaaaaaaa",
    }
    assert json.loads(found["repositories"]) == {
        "hostbox-template-base": {"aaaaaaaaaaaa": "l"}
    }
    assert found["blobs/sha256/l"] == b"the layer"


def test_a_load_the_engine_refuses_says_its_words(engine, monkeypatch):
    monkeypatch.setenv("FAIL", "no space left on device")
    with pytest.raises(Failed, match="docker load failed: no space left on device"):
        release.load_as(engine[1], VERSION)
