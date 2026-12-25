"""A release's template is one image, which the classic image store names by its
config's digest and the containerd store by its manifest's. An install, a rerun, an
upgrade, a rollback, and a build on the release's base find it by the id this engine
gives it, read from the release's own archive, and an archive whose ids do not hold is
refused before anything changes."""

import hashlib
import io
import json
import subprocess
import tarfile
from types import SimpleNamespace

import pytest
from install_fakes import FACTS, Machine, release_at

from hostbox.cli import template
from hostbox.host import install as host
from hostbox.host.box import Box, Failed
from hostbox.host.plan import Refused

INFO = {
    False: '[["Backing Filesystem","extfs"],["Supports d_type","true"]]',
    True: '[["driver-type","io.containerd.snapshotter.v1"]]',
}


def sha(data):
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def at(data):
    return f"blobs/sha256/{sha(data)}"


def saved(layer=b"layer", index=True, spoil=""):
    """An archive as `docker save` on Engine 25 or newer writes it, and its two ids:
    `index.json` names a manifest of the config and layers `manifest.json` names."""
    config = json.dumps({"rootfs": {"diff_ids": [f"sha256:{sha(layer)}"]}}).encode()
    other = json.dumps({"rootfs": {"diff_ids": []}}).encode()
    named = sha(other if spoil == "other image" else config)
    size = len(layer) + (spoil == "layer size")
    layers = [{"digest": f"sha256:{sha(layer)}", "size": size}]
    manifest = json.dumps({"config": {"digest": f"sha256:{named}"}, "layers": layers})
    amd64 = json.dumps({"config": {"digest": f"sha256:{sha(other)}"}, "layers": []})
    two = [{"digest": f"sha256:{sha(each)}"} for each in (manifest, amd64)]
    nested = json.dumps({"manifests": two[: 1 + (spoil == "two platforms")]}).encode()
    files = {at(b): b for b in (config, other, manifest, amd64, nested, layer)}
    if spoil == "no layer":
        del files[at(layer)]
    if spoil == "blob":
        files[at(config)] = config + b" "
    entry = {"Config": at(config), "Layers": [at(layer)]}
    files["manifest.json"] = json.dumps([entry] * (1 + (spoil == "two images")))
    top = sha(nested if spoil in ("nested", "two platforms") else manifest)
    if index:
        files["index.json"] = json.dumps({"manifests": [{"digest": f"sha256:{top}"}]})
        layout = "2.0.0" if spoil == "layout" else "1.0.0"
        files["oci-layout"] = json.dumps({"imageLayoutVersion": layout})
    if spoil == "alias index":  # one file to a loader, which cleans the path
        alias = {"manifests": [{"digest": two[1]["digest"]}]}
        files["z/../index.json"] = json.dumps(alias)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for name, data in files.items():
            data = data.encode() if isinstance(data, str) else data
            member = tarfile.TarInfo(name)
            member.size = len(data)
            if spoil == "link index" and name == "index.json":
                member.type, member.linkname, member.size = tarfile.SYMTYPE, "x", 0
                data = b""
            archive.addfile(member, io.BytesIO(data))
    return buffer.getvalue(), (sha(config)[:12], top[:12])


class Engine(Machine):
    """An engine on one image store, which holds only the images it loaded."""

    def __init__(self, root, containerd):
        super().__init__(root)
        self.containerd = containerd

    def __call__(self, argv):
        argv = tuple(map(str, argv))
        if argv[:2] == ("docker", "info"):
            self.calls.append(argv)
            return INFO[self.containerd]
        if argv[:2] == ("docker", "tag") and argv[2] not in self.images:
            self.calls.append(argv)
            raise Failed(f"No such image: {argv[2]}:latest")
        if argv[:3] == ("docker", "load", "-i") and argv[3].endswith("base.tar"):
            with tarfile.open(argv[3]) as archive:
                if self.containerd:
                    said = json.load(archive.extractfile("index.json"))["manifests"][0]
                    self.images.add(said["digest"].removeprefix("sha256:")[:12])
                else:
                    said = json.load(archive.extractfile("manifest.json"))[0]
                    self.images.add(said["Config"].rsplit("/", 1)[1][:12])
        return super().__call__(argv)


@pytest.fixture(
    params=[(False, True), (True, False)], ids=["to-containerd", "to-classic"]
)
def crossed(request, tmp_path, monkeypatch):
    """A release built on one store, and a host whose engine is on the other."""
    built, store = request.param
    monkeypatch.setattr("hostbox.cli.parser.MAC", False)
    (root := tmp_path / "root").mkdir()
    engine = Engine(root, store)
    body, ids = saved()
    release = release_at(tmp_path / "release", image=ids[built], body=body)
    box = Box(root=root, run=engine, ready=lambda: None, gid=engine.gid)
    held = root / "var/lib/hostbox/templates/base"
    return SimpleNamespace(box=box, engine=engine, release=release, built=built,
                           here=ids[store], there=ids[built], held=held)  # fmt: skip


def test_an_install_and_a_rerun_find_the_image_this_engine_loaded(crossed):
    c = crossed
    host.install(c.box, c.release, FACTS)
    tagged = ("docker", "tag", c.here, f"hostbox-template-base:{c.here}")
    assert tagged in c.engine.calls
    assert not [call for call in c.engine.calls if c.there in " ".join(call)]
    assert [path.name for path in c.held.iterdir()] == [c.here]
    host.install(c.box, c.release, FACTS)
    loaded = [call for call in c.engine.calls if call[:2] == ("docker", "load")]
    assert [call[-1].rsplit("/", 1)[1] for call in loaded] == ["base.tar", "egress.tar"]


def test_an_upgrade_and_a_rollback_keep_each_version_by_this_engines_id(
    crossed, tmp_path
):
    c = crossed
    host.install(c.box, c.release, FACTS)
    body, ids = saved(b"a newer layer")
    newer = release_at(tmp_path / "newer", "0.2.0", ids[c.built], body)
    host.upgrade(c.box, newer, FACTS)
    new = ids[not c.built]
    assert sorted(path.name for path in c.held.iterdir()) == sorted([c.here, new])
    assert ("docker", "tag", new, "hostbox-template-base:latest") in c.engine.calls
    c.engine.calls = []
    host.rollback(c.box)
    assert ("docker", "tag", c.here, "hostbox-template-base:latest") in c.engine.calls


def test_a_build_on_the_release_base_names_the_image_this_engine_holds(
    crossed, monkeypatch
):
    def docker(*argv, **_):
        out = INFO[crossed.engine.containerd] if argv[0] == "info" else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    monkeypatch.setattr(template, "RELEASE", crossed.release.folder)
    monkeypatch.setattr(template, "docker", docker)
    assert template.base_version(template.release_manifest()) == crossed.here


def test_an_index_of_one_image_names_it_on_the_containerd_store(tmp_path):
    body, ids = saved(spoil="nested")
    release = release_at(tmp_path / "nested", image=ids[1], body=body)
    assert [each[:12] for each in release.ids("base", whole=True)] == list(ids)


SPOILS = ["blob", "other image", "no index", "version", "two images"]


MORE = ["two platforms", "no layer", "layer size"]
MORE += ["alias index", "link index", "layout"]


@pytest.mark.parametrize("spoil", SPOILS + MORE)
def test_an_archive_whose_ids_do_not_hold_is_refused_before_any_change(
    box, machine, tmp_path, spoil
):
    body, ids = saved(index=spoil != "no index", spoil=spoil)
    image = "aaaaaaaaaaaa" if spoil == "version" else ids[0]
    release = release_at(tmp_path / "spoilt", image=image, body=body)
    with pytest.raises(Refused, match="base.tar"):
        host.install(box, release, FACTS)
    assert machine.changing() == []
