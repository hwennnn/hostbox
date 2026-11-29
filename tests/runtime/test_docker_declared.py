import asyncio
import re
from unittest.mock import AsyncMock
from urllib.parse import unquote

import pytest

from hostbox.runtime import base
from hostbox.runtime.docker import DockerRuntime

DIGEST = f"sha256:{'d' * 64}"
BASE = f"sha256:{'b' * 64}"
DECLARED = {"/spill/": {}, "//cache": {}, "/data": {}, "/tmp": {}, "/dev/shm": {}}
HIDING = [{"/from/home": {}}, {"/from": {}}, {"/": {}}, {"/to/x/": {}}]


def image(id, name, tag, v):
    tags, labels = [f"hostbox-template-{name}:{tag}"], {"hostbox.template": name}
    return {"Id": id, "Labels": labels, "RepoTags": tags, "Config": {"Volumes": v}}


def clean(path):
    return "/" + "/".join(part for part in path.split("/") if part)


def anonymous(declared, body):
    """The engine's rule: a declared volume that no mount and no tmpfs of the
    create body has at its clean path gets an anonymous volume."""
    host = body["HostConfig"]
    taken = {m["Target"] for m in host.get("Mounts") or []}
    taken |= set(host.get("Tmpfs") or {})
    return sorted(clean(p) for p in declared if clean(p) not in taken)


class Made(Exception):
    """The machine's container is made: what follows is not this test's."""


class Engine:
    def __init__(self, volumes=DECLARED, inspected=200, images=None):
        self.images = images or [image(DIGEST, "t", "latest", volumes)]
        self.inspected, self.bodies, self.made = inspected, {}, []

    async def request(self, method, path, body=None, **_):
        path = unquote(path)
        for each in self.images:
            if path == f"/images/{each['Id']}/json":
                return self.inspected, each
        if path.startswith("/images/json"):
            return 200, self.images
        if path.startswith("/volumes/create"):
            self.made.append(body["Name"])
            return 201, body
        if path.startswith("/containers/create"):
            name = re.search(r"name=([^&]+)", path)[1]
            self.bodies[name] = body
            if name.startswith("hostbox-m-"):
                raise Made
            return 201, {"Id": "c"}
        if path.startswith("/containers/json") or path.startswith("/volumes?"):
            return 200, [] if "containers" in path else {"Volumes": []}
        if method == "DELETE":
            return 204, None
        if path.endswith("/wait"):
            return 200, {"StatusCode": 0}
        if path.endswith("/attach?stream=1&stdout=1&stderr=1"):
            reader = asyncio.StreamReader()
            reader.feed_data(b"\x01\x00\x00\x00\x00\x00\x00\x024\n")
            reader.feed_eof()
            return reader, AsyncMock(close=lambda: None)
        return 404, None


def spec():
    none = base.NoNetwork()
    return base.InstanceSpec("i-a", "m-a", "ours", "r", DIGEST, 1, 512, none, {}, False)


def runtime_on(engine):
    runtime = DockerRuntime("ours", AsyncMock(request=engine.request))
    runtime._disk_owners = AsyncMock(return_value={"ours"})
    runtime._disk_uid = AsyncMock(return_value=201000)
    runtime._sealed = AsyncMock(return_value=[])
    return runtime


def created(engine):
    """Up to the machine's container create, which the stand-in ends."""
    runtime = runtime_on(engine)
    with pytest.raises(Made):
        asyncio.run(runtime.ensure_instance(spec()))


def test_a_machine_on_an_image_that_declares_volumes_leaves_the_engine_none_to_make():
    engine = Engine()
    created(engine)
    body = engine.bodies["hostbox-m-a"]
    assert anonymous(DECLARED, body) == []
    assert body["Healthcheck"] == {"Test": ["NONE"]}
    tmpfs = body["HostConfig"]["Tmpfs"]
    bounded = "rw,nosuid,nodev,noexec,size=64m,nr_inodes=4096"
    assert tmpfs["/spill"] == tmpfs["/cache"] == bounded
    assert tmpfs["/tmp"].startswith("rw,exec,") and "/data" not in tmpfs


@pytest.mark.parametrize(
    ("path", "why"),
    [("/usr/local/bin", "hide /usr/local/bin/hostbox-init"), ("/", "hide /usr/local"),
     ("/etc", "hide /etc/hostbox/passwd"), ("/data/db", "under /data"),
     ("/tmp/x", "under /tmp"), ("/sys", "on /sys"), ("/run/hostbox", "under /run")],
)  # fmt: skip
def test_a_version_whose_declared_volume_would_break_its_machine_is_refused(path, why):
    engine = Engine({path: {}})
    with pytest.raises(base.HostRefused) as refused:
        asyncio.run(runtime_on(engine).ensure_instance(spec()))
    assert f"declares VOLUME {path}" in refused.value.reason
    assert why in refused.value.reason and engine.bodies == {}


def test_an_image_whose_declaration_cannot_be_read_is_not_made_into_a_machine():
    unread = Engine(volumes=["/spill"]), Engine({"spill": {}}), Engine(inspected=500)
    for engine in unread:
        with pytest.raises(base.RuntimeUnavailable, match="declares"):
            created(engine)
        assert engine.bodies == {}


def test_a_version_whose_image_is_gone_is_refused_before_anything_is_made():
    """Were the create sent, an image put back meanwhile would get the engine's
    own volumes with no cover."""
    engine = Engine({"/spill": {}}, inspected=404)
    with pytest.raises(base.HostRefused, match="is gone from the Docker engine"):
        created(engine)
    assert engine.bodies == {}


def test_a_holder_and_a_copy_helper_cover_the_declared_volumes_read_only():
    engine = Engine(images=[image(DIGEST, "base", "latest", DECLARED)])
    runtime = DockerRuntime("ours", AsyncMock(request=engine.request))
    disk = ["hostbox-disk-m-a"]
    assert asyncio.run(runtime._keep("hostbox-keep-disk-m-a", "disk", disk))
    assert asyncio.run(runtime._copy("hostbox-disk-m-a", "hostbox-copy-s", (0, 0))) == 4
    for name in ("hostbox-keep-disk-m-a", "copy-hostbox-copy-s"):
        body = engine.bodies[name]
        assert anonymous(DECLARED, body) == [], name
        assert body["Healthcheck"] == {"Test": ["NONE"]}
        assert body["HostConfig"]["Tmpfs"]["/spill"].startswith("ro,size=4k,")


@pytest.mark.parametrize("v", HIDING)
def test_a_copy_runs_in_base_and_never_where_a_declared_volume_hides_a_tree(v):
    """An older version of another template lists before base:latest."""
    older = image(DIGEST, "t", "d" * 12, v)
    engine = Engine(images=[older, image(BASE, "base", "latest", None)])
    runtime = runtime_on(engine)
    assert asyncio.run(runtime._copy("hostbox-disk-m-a", "hostbox-copy-s", (0, 0))) == 4
    assert asyncio.run(runtime._keep("hostbox-keep-disk-m-a", "disk", ["v"]))
    for name in ("copy-hostbox-copy-s", "hostbox-keep-disk-m-a"):
        assert engine.bodies[name]["Image"] == BASE, name
    runtime = runtime_on(engine := Engine(images=[image(DIGEST, "t", "latest", v)]))
    with pytest.raises(base.HostRefused, match="declares VOLUME") as refused:
        asyncio.run(runtime.save_snapshot("m-a", "s"))
    assert "hostbox template build base" in refused.value.reason
    assert engine.made == ["hostbox-copy-s"] and engine.bodies == {}  # no seal
    assert not asyncio.run(runtime._keep("hostbox-keep-disk-x", "disk", ["from", "to"]))
