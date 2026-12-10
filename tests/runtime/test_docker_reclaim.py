import asyncio
import json
from contextlib import nullcontext
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from hostbox.host import builds
from hostbox.runtime import base
from hostbox.runtime.docker import GIB, HOLD, INSTALL, MACHINE, TEMPLATE, DockerRuntime

OLD, NEW = "a" * 12, "b" * 12
DISK = "hostbox-keep-disk-m1"
MiB = 2**20


def image(template_id, version, *tags, labelled=True):  # `own`: what removal frees
    labels = {TEMPLATE: template_id} if labelled else {}
    return {"Id": f"sha256:{version}{'0' * 52}", "RepoTags": list(tags),
            "Labels": labels, "Size": 900 * MiB, "own": 300 * MiB}  # fmt: skip


def dev(version, *tags, **kw):
    return image("dev", version, *(f"hostbox-template-dev:{t}" for t in tags), **kw)


class Engine:
    """Tags, images, and the containers on them, as the Engine API keeps them."""

    def __init__(self, *images):
        self.images, self.containers, self.deleted = list(images), {}, []
        self.volumes = []
        self.driver = []  # the graph drivers' store; containerd's says its type

    def find(self, ref):
        return next((x for x in self.images if ref in (x["Id"], *x["RepoTags"])), None)

    def container(self, ref):
        return next(n for n, c in self.containers.items() if ref in (n, c["Id"]))

    def used(self, x):
        return [c for c in self.containers.values() if c["ImageID"] == x["Id"]]

    async def request(self, method, path, body=None, **_):
        url, query = urlsplit(path), parse_qs(urlsplit(path).query)
        part = unquote(url.path).split("/")
        filters = json.loads(query.get("filters", ["{}"])[0])
        if url.path == "/system/df":
            return 200, {"LayersSize": 5 * 2**30 + sum(x["own"] for x in self.images)}
        if url.path == "/info":
            return 200, {"DriverStatus": self.driver}
        if method == "GET" and url.path == "/images/json":
            keys = [x.partition("=")[0] for x in filters.get("label", [])]
            return 200, [x for x in self.images if all(k in x["Labels"] for k in keys)]
        if method == "GET" and part[1] == "images":
            if not (x := self.find(part[2])):
                return 404, {"message": "No such image"}
            return 200, {"Id": x["Id"], "RepoTags": x["RepoTags"],
                         "Config": {"Labels": x["Labels"]}}  # fmt: skip
        if method == "DELETE" and part[1] == "images":
            self.deleted.append(part[2])
            if not (x := self.find(part[2])):
                return 404, {"message": "No such image"}
            if part[2] in x["RepoTags"]:
                if x["RepoTags"] == [part[2]] and self.used(x) and "force" not in query:
                    return 409, {"message": "must be forced"}
                x["RepoTags"].remove(part[2])
                if x["RepoTags"] or self.used(x) and self.driver:
                    return 200, [{"Untagged": part[2]}]
            elif len(x["RepoTags"]) > 1 or self.used(x):
                return 409, {"message": "conflict: unable to delete"}
            self.images.remove(x)
            return 200, [{"Deleted": x["Id"]}]
        if method == "GET" and url.path == "/containers/json":
            found = self.containers.values()
            if ancestor := filters.get("ancestor"):  # and images built from it
                under = getattr(self, "children", {})
                found = [c for c in found if ancestor[0] in
                         (c["ImageID"], under.get(c["ImageID"]))]  # fmt: skip
            keys = [x.partition("=")[0] for x in filters.get("label", [])]
            return 200, [c for c in found if all(k in c["Labels"] for k in keys)]
        if url.path == "/volumes":
            return 200, {"Volumes": self.volumes}
        if url.path.endswith("/start"):
            self.containers[self.container(part[2])]["State"] = "running"
            return 204, None
        if url.path.endswith("/rename"):
            new, c = query["name"][0], self.containers.pop(self.container(part[2]))
            self.containers[new] = c | {"Names": [f"/{new}"]}
            return 204, None
        if method == "GET" and (c := self.containers.get(part[2])):
            return 200, {"Image": c["ImageID"]}
        if url.path == "/containers/create":
            if not (x := self.find(body["Image"])):
                return 404, {"message": "No such image"}
            labels = x["Labels"] | body["Labels"]  # the engine adds the image's
            self.run(query["name"][0], x["Id"], labels, body)
            return 201, {"Id": query["name"][0]}
        if method == "DELETE" and part[1] == "containers":
            self.containers.pop(self.container(part[2]))
            return 204, None
        return 200, {"Volumes": []} if url.path == "/volumes" else []

    def run(self, name, image_id, labels, body=None):
        sent = (body or {}).get("HostConfig", {}).get("Mounts", [])
        mounts = [{"Type": "volume", "Name": m["Source"],
                   "Destination": m.get("Target", f"/{m['Source']}")}
                  for m in sent]  # fmt: skip
        command = " ".join((body or {}).get("Entrypoint") or ())
        self.containers[name] = {"Id": f"id-{name}", "Names": [f"/{name}"],
                                 "Labels": labels, "ImageID": image_id,
                                 "Mounts": mounts, "Command": command}  # fmt: skip


def runtime_on(engine):
    runtime = DockerRuntime("ours", Mock(request=engine.request), holding=bool)
    asyncio.run(runtime.hold_templates())
    return runtime


def test_an_unnamed_version_goes_with_its_holder_and_gives_back_its_own_bytes():
    engine = Engine(image("base", NEW, f"hostbox-template-base:{NEW}"),
                    dev(OLD, OLD), dev(NEW, NEW, "latest"))  # fmt: skip
    runtime, old = runtime_on(engine), engine.images[1]["Id"]
    assert asyncio.run(runtime.remove_template("dev", old)) == 300 * MiB
    assert [x["Id"][7:19] for x in engine.images] == [NEW, NEW]
    asyncio.run(runtime.hold_templates())
    held = {f"hostbox-hold-ours-{x}-{NEW}" for x in ("base", "dev")}
    assert runtime.put_back == 0 and set(engine.containers) == held


def test_another_tag_or_container_keeps_the_version_whole_and_the_log_says_which(
    caplog,
):
    engine = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest"), dev("c" * 12, "c" * 12),
                    dev("d" * 12, "d" * 12), dev("e" * 12, "e" * 12))  # fmt: skip
    engine.images[0]["RepoTags"].append("mine:keep")
    runtime = runtime_on(engine)
    engine.run("owners-app", engine.images[2]["Id"], {TEMPLATE: "dev"})
    engine.run("owners-stopped", engine.images[3]["Id"], {TEMPLATE: "dev"})
    engine.run("theirs", engine.images[4]["Id"], {INSTALL: "theirs", TEMPLATE: "dev"})
    engine.driver = [["driver-type", "io.containerd.snapshotter.v1"]]
    held = set(engine.containers)
    for x in (*engine.images[:1], *engine.images[2:]):  # no untag by name, no force
        with pytest.raises(base.RuntimeUnavailable):
            asyncio.run(runtime.remove_template("dev", x["Id"]))
        assert f"hostbox-template-dev:{x['Id'][7:19]}" in x["RepoTags"]
    assert engine.deleted == [] and set(engine.containers) == held
    assert "mine:keep" in caplog.text and "owners-app" in caplog.text


def test_a_holder_of_a_version_built_from_it_does_not_keep_the_older_one():
    engine = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest"))
    runtime, old = runtime_on(engine), engine.images[0]["Id"]
    engine.children = {engine.images[1]["Id"]: old}  # the filter gives both holders
    assert asyncio.run(runtime.remove_template("dev", old)) > 0
    assert set(engine.containers) == {f"hostbox-hold-ours-dev-{NEW}"}


def test_one_hostbox_did_not_label_or_build_the_newest_and_base_stay(tmp_path):
    planted, built = dev(OLD, OLD, labelled=False), dev("c" * 12, "c" * 12)
    engine = Engine(planted, dev(NEW, NEW, "latest"), image("base", "d" * 12, "x:y"),
                    built)  # fmt: skip
    runtime = runtime_on(engine)
    for x in engine.images[:2]:
        assert asyncio.run(runtime.remove_template("dev", x["Id"])) == 0
    with pytest.raises(ValueError):
        asyncio.run(runtime.remove_template("base", engine.images[2]["Id"]))
    engine.run("owners-service", built["Id"], {HOLD: "dev", TEMPLATE: "dev"})
    with pytest.raises(base.RuntimeUnavailable, match="cannot move"):
        asyncio.run(runtime.remove_template("dev", built["Id"]))
    runtime.made = lambda: nullcontext({engine.images[1]["Id"]})  # not `built`
    with pytest.raises(base.RuntimeUnavailable, match="not an image this install"):
        asyncio.run(runtime.remove_template("dev", built["Id"]))
    runtime.made = lambda: builds.tagging(tmp_path, wait=False)  # a build tagging
    with builds.tagging(tmp_path), pytest.raises(base.RuntimeUnavailable):
        asyncio.run(runtime.remove_template("dev", built["Id"]))
    assert engine.deleted == [] and len(engine.images) == 4 and built["RepoTags"]
    held = {"owners-service", f"hostbox-hold-ours-dev-{'c' * 12}"}
    assert held <= set(engine.containers)


def test_a_disk_holder_moves_to_the_newest_only_once_its_replacement_is_made():
    engine = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest"))
    runtime, old = runtime_on(engine), engine.images[0]["Id"]
    labels, mounts = {INSTALL: "ours", HOLD: "disk"}, [{"Source": "hostbox-upper-m1"}]
    made = {INSTALL: "ours", MACHINE: "m1"}  # an older release's holder of the disk
    engine.volumes = [{"Name": "hostbox-upper-m1", "Labels": made, "Options": None},
                      {"Name": "hostbox-disk-m1", "Labels": made | {GIB: "1"},
                       "Options": {"type": "overlay"}}]  # fmt: skip
    anonymous = {"Source": "0" * 64, "Target": "/spill"}  # an image's, before covers
    engine.run(DISK, old, labels, {"HostConfig": {"Mounts": [*mounts, anonymous]}})
    newest = engine.images.pop()  # so no other version is there to move it to
    with pytest.raises(base.RuntimeUnavailable, match=DISK):
        asyncio.run(runtime.remove_template("dev", old))
    assert engine.containers[DISK]["ImageID"] == old and engine.deleted == []
    assert f"hostbox-hold-ours-dev-{OLD}" in engine.containers
    engine.images.append(newest)
    runtime.newest = None  # listed again at the next make
    assert asyncio.run(runtime.remove_template("dev", old)) > 0
    [keep] = set(engine.containers) - {f"hostbox-hold-ours-dev-{NEW}"}
    keep = engine.containers[keep]
    assert keep["ImageID"][7:19] == NEW and keep["Labels"][HOLD] == "volumes"
    assert keep["State"] == "running" and keep["Mounts"] == [{"Type": "volume",
        "Name": "hostbox-upper-m1", "Destination": "/hostbox-upper-m1"}]  # fmt: skip


def test_a_tag_moved_after_the_checks_never_sends_a_removal_to_another_image():
    planted, built = dev("f" * 12, labelled=False), dev(OLD, OLD)
    engine = Engine(built, dev(NEW, NEW, "latest"), planted)
    runtime, real = runtime_on(engine), engine.request
    own = f"hostbox-template-dev:{OLD}"

    async def moved(method, path, body=None, **kw):
        if path.startswith("/system/df") and (old := engine.find(own)):
            old["RepoTags"].remove(own)
            planted["RepoTags"].append(own)
        return await real(method, path, body, **kw)

    runtime.engine = Mock(request=moved)
    assert asyncio.run(runtime.remove_template("dev", built["Id"])) > 0
    assert engine.deleted == [built["Id"]]  # by id alone, never by the name
    assert planted in engine.images and own in planted["RepoTags"]


@pytest.mark.parametrize("text", ['{"hostbox-egress:o": 1}', "[]", '{"t": '])
def test_a_built_record_hostbox_cannot_read_removes_no_version_and_says_why(
    tmp_path, text
):
    """As hostboxd holds it for gc: which images this install tagged is unknown, so
    none goes, and the record stays as it was."""
    engine = Engine(dev(OLD, OLD), dev(NEW, NEW, "latest"))
    runtime = runtime_on(engine)
    (tmp_path / "built.json").write_text(text)
    runtime.made = lambda: builds.tagging(
        tmp_path, wait=False, unread=base.RuntimeUnavailable
    )
    with pytest.raises(base.RuntimeUnavailable, match="cannot tell which images"):
        asyncio.run(runtime.remove_template("dev", engine.images[0]["Id"]))
    assert engine.deleted == [] and len(engine.images) == 2
    assert (tmp_path / "built.json").read_text() == text
