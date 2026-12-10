"""A Docker install loads the egress proxy's image the release carries, so the first
`allowlist` machine waits on no build and needs no network."""

import hashlib
import io
import json
import tarfile
from dataclasses import replace
from unittest.mock import Mock

import pytest
from install_fakes import FACTS, PROXY, proxy_archive, release_at, tree

from hostbox.host import builds, own
from hostbox.host import install as host
from hostbox.host import release as archives
from hostbox.host.box import Failed
from hostbox.host.plan import Refused

LOADED = ("docker", "load", "-i")


def loads(machine):
    return [c for c in machine.calls if c[:3] == LOADED and c[3].endswith("egress.tar")]


def test_an_install_loads_the_proxy_image_and_records_it_for_the_purge(
    box, machine, release
):
    host.install(box, release, FACTS)
    assert len(loads(machine)) == 1 and PROXY in machine.images
    data = machine.root / "var/lib/hostbox"
    built = json.loads((data / "built.json").read_text())
    images = json.loads((data / "images.json").read_text())
    assert built[PROXY]["gave"] == f"sha256:{'e' * 64}"
    assert images["images"] == images["made"] == [built[PROXY]["gave"]]
    started = [c for c in machine.calls if c[:2] == ("systemctl", "enable")][-1]
    assert machine.calls.index(loads(machine)[0]) < machine.calls.index(started)


def test_a_tag_the_engine_holds_is_not_loaded_again(box, machine, release):
    host.install(box, release, FACTS)
    host.install(box, release, FACTS)
    assert len(loads(machine)) == 1


def test_an_archive_that_is_not_the_manifests_is_refused(box, machine, release):
    (release.folder / "templates/egress.tar").write_bytes(b"another image")
    with pytest.raises(Refused, match="egress.tar does not match the release manifest"):
        host.install(box, release, FACTS)
    assert not loads(machine) and PROXY not in machine.images


def test_a_proxy_the_release_does_not_run_is_refused(box, machine, release):
    manifest = json.loads((release.folder / "manifest.json").read_text())
    manifest["egress"]["tag"] = "hostbox-egress:000000000000"
    (release.folder / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(Refused, match=f"not {PROXY}, which this release runs"):
        host.install(box, type(release).at(release.folder), FACTS)
    assert not loads(machine)


def test_an_upgrade_loads_a_proxy_the_engine_lacks_before_hostboxd_stops(
    box, machine, release, tmp_path
):
    host.install(box, release, FACTS)
    machine.images.discard(PROXY)  # as an older release left the engine
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, FACTS)
    [_, loaded] = loads(machine)
    stopped = machine.calls.index(("systemctl", "stop", "hostboxd"))
    assert machine.calls.index(loaded) < stopped and PROXY in machine.images


def archive(path, members):
    with tarfile.open(path, "w") as made:
        for name, data in members.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            made.addfile(member, io.BytesIO(data))


def test_a_layer_the_proxy_shares_with_base_travels_once_and_loads_whole(tmp_path):
    shared, own = "blobs/sha256/" + "d" * 64, "blobs/sha256/" + "p" * 64
    listed = json.dumps([{"Config": "c", "Layers": [shared, own]}]).encode()
    held = {"manifest.json": listed, shared: b"debian", own: b"python", "c": b"{}"}
    archive(saved := tmp_path / "saved.tar", held)
    archive(base := tmp_path / "base.tar", {shared: b"debian", "other": b"node"})
    with (left := tmp_path / "egress.tar").open("wb") as output:
        archives.retag(saved, output, PROXY, archives.shared(saved, base))
    assert shared not in tarfile.open(left).getnames()
    with (whole := tmp_path / "whole.tar").open("wb") as output:
        archives.filled(left, base, output)
    with tarfile.open(whole) as found:
        assert sorted(found.getnames()) == sorted([shared, own, "c", "manifest.json"])
        assert found.extractfile(shared).read() == b"debian"


def test_a_failed_load_leaves_no_claim_on_an_image_the_owner_adds_later(
    box, machine, release
):
    def run(argv):
        if tuple(argv[:3]) == LOADED and str(argv[3]).endswith("egress.tar"):
            raise Failed("docker load failed: no space left on device")
        return machine(argv)

    with pytest.raises(Failed, match="no space left"):
        host.install(replace(box, run=run), release, FACTS)
    data = machine.root / "var/lib/hostbox"
    assert PROXY not in builds.read(data / "images.json").get("before", {})
    owners = "sha256:" + "0" * 64  # put under the tag, and noted as hostboxd finds it
    builds.proxy_image(data, PROXY, None, [owners])
    assert owners not in builds.read(data / "images.json").get("images", [])
    assert PROXY not in builds.read(data / "built.json")


def test_a_load_whose_image_the_engine_could_not_be_asked_about_keeps_its_claim(
    box, machine, release
):
    """An engine that does not answer says nothing of the tag: the claim stays, and
    the image is recorded once `hostboxd` finds it, as it does one it builds."""
    loaded, asked = [], []

    def run(argv):
        argv = tuple(argv)
        if argv[:3] == LOADED and str(argv[3]).endswith("egress.tar"):
            loaded.append(argv)
        elif loaded and not asked and argv == ("docker", *builds.INSPECT, PROXY):
            asked.append(argv)
            raise Failed("docker failed: Cannot connect to the Docker daemon")
        return machine(argv)

    host.install(replace(box, run=run), release, FACTS)
    data = machine.root / "var/lib/hostbox"
    assert asked and PROXY in builds.read(data / "images.json").get("before", {})
    image = machine(("docker", *builds.INSPECT, PROXY)).strip()
    builds.proxy_image(data, PROXY, None, [image])
    assert image in builds.read(data / "images.json").get("images", [])


@pytest.mark.parametrize("when", ["before a change", "once it began"])
def test_a_refused_upgrade_leaves_no_unfinished_upgrade(
    box, machine, release, tmp_path, monkeypatch, when
):
    host.install(box, release, FACTS)
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    if when == "before a change":
        (newer.folder / "templates/egress.tar").write_bytes(b"damaged")
    else:  # however late a refusal comes
        monkeypatch.setattr(host, "add_proxy", Mock(side_effect=Refused("refused")))
    before, machine.calls = tree(machine.root), []
    with pytest.raises(Refused, match="egress.tar does not match the release|refused"):
        host.upgrade(box, newer, FACTS)
    assert not box.at(own.UPGRADING).exists()
    assert ("systemctl", "stop", "hostboxd") not in machine.calls
    if when == "before a change":
        assert tree(machine.root) == before and machine.changing() == []


def test_an_archive_naming_another_image_is_refused_before_anything_changes(
    box, machine, release
):
    proxy_archive(path := release.folder / "templates/egress.tar", [PROXY, "debian:x"])
    manifest = json.loads((release.folder / "manifest.json").read_text())
    manifest["egress"]["sha256"] = archives.sha256(path)
    (release.folder / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(Refused, match=r"egress.tar is not one whole .*debian:x"):
        host.install(box, type(release).at(release.folder), FACTS)
    assert not loads(machine) and machine.changing() == []


def blob(data):
    return f"blobs/sha256/{hashlib.sha256(data).hexdigest()}", data


@pytest.mark.parametrize("name", [PROXY, "hostbox-egress:another"])
def test_an_index_naming_another_image_is_refused(tmp_path, name):
    config = blob(b"{}")
    manifest = blob(json.dumps({"config": {"digest": f"sha256:{config[0][13:]}"},
                                "layers": []}).encode())  # fmt: skip
    said = {"io.containerd.image.name": f"docker.io/library/{name}"}
    top = {"digest": f"sha256:{manifest[0][13:]}", "annotations": said}
    index = {"manifests": [top]}
    saved = [{"Config": config[0], "RepoTags": [PROXY], "Layers": []}]
    archive(path := tmp_path / "egress.tar", dict([config, manifest], **{
        "manifest.json": json.dumps(saved).encode(),
        "index.json": json.dumps(index).encode(),
        "oci-layout": b'{"imageLayoutVersion": "1.0.0"}',
    }))  # fmt: skip
    if name == PROXY:
        assert archives.saved_ids(path, PROXY)[1] == manifest[0][13:]
    else:
        with pytest.raises(Refused, match=f"index.json names docker.io/library/{name}"):
            archives.saved_ids(path, PROXY)
