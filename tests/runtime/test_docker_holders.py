import asyncio
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, unquote, urlsplit

import pytest

from hostbox.api.routes import chosen
from hostbox.runtime import base
from hostbox.runtime.docker import HOLD, INSTALL, TEMPLATE, UID, DockerRuntime

OLD, NEW = "a" * 12, "b" * 12


def image(template_id, version, *tags):
    return {
        "Id": f"sha256:{version}{'0' * 52}", "Labels": {TEMPLATE: template_id},
        "Config": {"Labels": {TEMPLATE: template_id}},
        "RepoTags": [f"hostbox-template-{template_id}:{tag}" for tag in tags],
    }  # fmt: skip


class Engine:
    """Images and containers as the Engine API lists them, filtered by label."""

    def __init__(self, *images):
        self.images, self.containers, self.calls = list(images), {}, []
        self.taken = set()

    async def request(self, method, path, body=None, **_):
        self.calls.append((method, path))
        url, query = urlsplit(path), parse_qs(urlsplit(path).query)
        if url.path == "/containers/json" and "all" not in query:
            return 200, []  # running ones: a holder never runs
        if url.path.endswith("/json") and "filters" in query:
            wanted = json.loads(query["filters"][0])["label"]
            keys = [label.partition("=")[0] for label in wanted]
            found = self.images if "images" in url.path else self.containers.values()
            return 200, [x for x in found if all(k in x["Labels"] for k in keys)]
        if url.path.startswith("/images/") and url.path.endswith("/json"):
            ref = unquote(url.path[len("/images/") : -len("/json")])
            found = [x for x in self.images if ref in (x["Id"], *x["RepoTags"])]
            return (200, found[0]) if found else (404, {"message": "No such image"})
        if method == "POST" and url.path.endswith("/tag"):
            x = next(x for x in self.images if x["Id"] == url.path.split("/")[2])
            x["RepoTags"].append(f"{query['repo'][0]}:{query['tag'][0]}")
            return 201, None
        if url.path == "/containers/create":
            refs = {r: x["Id"] for x in self.images for r in (x["Id"], *x["RepoTags"])}
            if body["Image"] not in refs:
                return 404, {"message": f"No such image: {body['Image']}"}
            name = query["name"][0]
            if name in self.taken:
                return 409, {"message": f"the name /{name} is already in use"}
            self.containers[name] = {"Id": name, "Names": [f"/{name}"], "Body": body}
            self.containers[name]["Labels"] = body["Labels"]
            command = " ".join(body["Entrypoint"])
            self.containers[name] |= {"State": "created", "Command": command,
                                      "ImageID": refs[body["Image"]]}  # fmt: skip
            return 201, {"Id": name}
        if method == "POST" and url.path.endswith(("/start", "/stop")):
            verb = url.path.rsplit("/", 1)[1]
            state = "running" if verb == "start" else "exited"
            self.containers[url.path.split("/")[2]]["State"] = state
            return 204, None
        if method == "DELETE":
            self.containers.pop(url.path.split("/")[2])
            return 204, None
        return 200, {"Volumes": []} if url.path == "/volumes" else []


def holding(engine, only=lambda template_id: True, named=set):
    runtime = DockerRuntime(
        "ours", Mock(request=engine.request), holding=only, named=named
    )
    asyncio.run(runtime.hold_templates())
    return runtime


def states(engine):
    return {name: c["State"] for name, c in engine.containers.items()}


def test_each_listed_version_gets_a_holder_that_comes_back_when_removed():
    """The whole body: the image's own `sleep` alone runs, and nothing the image
    declares, a healthcheck, a volume, a working directory, runs or is written."""
    engine = Engine(image("base", OLD, OLD), image("base", NEW, "latest", NEW))
    engine.images[0]["Config"] = {"Volumes": {"/spill": {}, "/a/b": {}},
                                  "Healthcheck": {"Test": ["CMD", "dd"]}}  # fmt: skip
    runtime = holding(engine)
    assert set(engine.containers) == {f"hostbox-hold-ours-base-{v}" for v in (OLD, NEW)}
    body = engine.containers[f"hostbox-hold-ours-base-{OLD}"]["Body"]
    covered = "ro,size=4k,nr_inodes=1,noexec,nosuid,nodev"
    assert body == {
        "Image": f"hostbox-template-base:{OLD}", "Entrypoint": ["sleep", "2147483647"],
        "User": "65534:65534", "WorkingDir": "/", "StopSignal": "SIGKILL",
        "Healthcheck": {"Test": ["NONE"]}, "Labels": {INSTALL: "ours", HOLD: "base"},
        "HostConfig": {
            "NetworkMode": "none", "CapDrop": ["ALL"], "ReadonlyRootfs": True,
            "SecurityOpt": ["no-new-privileges"], "Memory": 16 * 2**20,
            "MemorySwap": 16 * 2**20, "PidsLimit": 8, "NanoCpus": 10**7,
            "IpcMode": "none", "Init": False,
            "Tmpfs": dict.fromkeys(["/a/b", "/spill"], covered),
            "RestartPolicy": {"Name": "unless-stopped"}, "LogConfig": {"Type": "none"},
            "CgroupParent": "",
        },
    }  # fmt: skip
    newest = engine.containers[f"hostbox-hold-ours-base-{NEW}"]["Body"]
    assert newest["HostConfig"]["Tmpfs"] == {}
    assert body["Labels"] == {INSTALL: "ours", HOLD: "base"}
    engine.containers.clear()  # docker container prune
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-base-{v}" for v in (OLD, NEW)}


def test_a_version_something_needs_has_a_running_holder_that_a_prune_leaves():
    """A prune of stopped containers and then of unused images, as one `docker system
    prune -a` does, takes an image only a stopped holder uses."""
    versions = [(OLD, OLD), (NEW, "latest", NEW)]
    engine = Engine(*(image(t, *v) for t in ("base", "shop") for v in versions))
    named = {("shop", OLD)}  # a stopped machine or a snapshot made from it
    runtime = holding(engine, named=lambda: named)
    hold = "hostbox-hold-ours-{}-{}".format
    assert states(engine) == {
        hold("base", OLD): "created", hold("base", NEW): "running",
        hold("shop", OLD): "running", hold("shop", NEW): "running",
    }  # fmt: skip
    named.clear()  # the machine is deleted: the version is let go on the next pass
    asyncio.run(runtime.hold_templates())
    assert states(engine)[hold("shop", OLD)] == "exited"
    named.add(("shop", OLD))
    engine.containers = {n: c for n, c in engine.containers.items()
                         if c["State"] == "running"}  # fmt: skip
    asyncio.run(runtime.hold_templates())
    assert states(engine)[hold("shop", OLD)] == "running"
    engine.calls.clear()
    asyncio.run(runtime.hold_templates())
    assert [m for m, _ in engine.calls] == ["GET", "GET"]  # nothing to change


def test_a_holder_that_runs_anything_else_is_made_again_before_it_runs():
    engine = Engine(image("base", NEW, "latest", NEW))
    name = f"hostbox-hold-ours-base-{NEW}"
    labels = {INSTALL: "ours", HOLD: "base"}
    engine.containers[name] = {
        "Id": name, "Names": [f"/{name}"], "Labels": labels, "State": "created",
        "Command": "/usr/local/bin/hostbox-init",
    }  # fmt: skip
    holding(engine)
    assert engine.containers[name]["Body"]["Entrypoint"] == ["sleep", "2147483647"]
    assert states(engine) == {name: "running"}
    assert ("POST", f"/containers/{name}/start") in engine.calls


def test_a_start_whose_template_version_is_gone_says_what_took_it_and_what_to_do():
    async def request(method, path, body=None, **_):
        if path.startswith("/volumes/"):
            return 200, {"Labels": {INSTALL: "ours", UID: "201000"}}
        if path.startswith("/containers/create"):
            return 404, {"message": f"No such image: sha256:{NEW}"}
        return 404, {"message": "no such container"}

    runtime = DockerRuntime("ours", Mock(request=request))
    spec = base.InstanceSpec("i-a", "m-a", "ours", "run-1", f"sha256:{NEW}", 1, 256,
                             base.NoNetwork(), {}, False, "shop")  # fmt: skip
    with pytest.raises(base.HostRefused) as refused:
        asyncio.run(runtime.ensure_instance(spec))
    said = refused.value.reason
    assert f"shop {NEW}" in said and "prune of unused Docker images" in said
    assert "--template shop" in said


def test_a_built_versions_holder_goes_once_its_image_is_gone():
    engine = Engine(image("shop", OLD, OLD), image("shop", NEW, "latest", NEW))
    runtime = holding(engine)
    del engine.images[0]
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-shop-{NEW}"}


@pytest.mark.parametrize("named", [set(), {("base", OLD)}], ids=["newest", "named"])
def test_a_restart_between_a_prune_and_its_repair_puts_tags_back_from_holders(named):
    engine = Engine(image("base", OLD, OLD), image("base", NEW, "latest", NEW))
    holding(engine, named=lambda: named)
    for x in engine.images:
        x["RepoTags"] = []  # the containerd image store's prune, of images in use
    restarted = holding(engine, named=lambda: named)  # hostboxd restarted
    listed = tuple(asyncio.run(restarted.list_templates()))
    assert [x.version for x in listed] == [OLD, NEW]
    assert chosen(listed, f"base@{OLD}", "docker").version == OLD  # a snapshot's
    hold = f"hostbox-hold-ours-base-{OLD}"
    assert states(engine) == {hold: "running" if named else "created",
                              f"hostbox-hold-ours-base-{NEW}": "running"}  # fmt: skip


def test_a_version_tagged_only_latest_is_held_by_its_id():
    """What a rollback to a release from before holders leaves."""
    engine = Engine(image("base", OLD, "latest"))
    holding(engine)
    body = engine.containers[f"hostbox-hold-ours-base-{OLD}"]["Body"]
    assert body["Image"] == f"sha256:{OLD}{'0' * 52}"


def test_a_holder_is_never_an_instance_or_foreign():
    runtime = holding(Engine(image("base", OLD, "latest", OLD)))
    runtime._egress = Mock(side_effect=lambda: asyncio.sleep(0))
    assert asyncio.run(runtime.list_instances()) == []
    assert asyncio.run(runtime.list_foreign()) == []


def test_only_the_templates_it_is_given_are_held_or_released():
    engine = Engine(image("base", OLD, "latest"), image("mine", NEW, "latest"))
    gone = "hostbox-hold-base-gone"
    labels = {HOLD: "base"}
    engine.containers[gone] = {"Id": gone, "Names": [f"/{gone}"], "Labels": labels}
    holding(engine, only=lambda template_id: template_id == "mine")
    assert set(engine.containers) == {gone, f"hostbox-hold-ours-mine-{NEW}"}
    engine.calls.clear()
    holding(engine, only=None)
    assert engine.calls == []


def test_a_holder_name_another_container_has_is_said_and_not_tried_by_id(caplog):
    engine = Engine(image("base", NEW, "latest", NEW))
    engine.taken.add(f"hostbox-hold-ours-base-{NEW}")
    holding(engine)
    assert not engine.containers and len(engine.calls) == 4  # one create, by tag
    assert caplog.messages == [
        f"cannot hold hostbox-hold-ours-base-{NEW}: 409 "
        f"{{'message': 'the name /hostbox-hold-ours-base-{NEW} is already in use'}}"
    ]


def test_a_version_from_before_the_install_is_held_only_while_this_install_names_it():
    old, new = image("dev", OLD, OLD), image("dev", NEW, "latest", NEW)
    named: set[tuple[str, str]] = set()
    engine = Engine(old, new)
    runtime = DockerRuntime(
        "ours", Mock(request=engine.request), holding=lambda template_id: True,
        before=frozenset({old["Id"]}), named=lambda: named,
    )  # fmt: skip
    listed = asyncio.run(runtime.list_templates())
    assert [(t.version, t.before_install) for t in listed] == [
        (OLD, True), (NEW, False)
    ]  # fmt: skip
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-dev-{NEW}"}
    named.add(("dev", OLD))  # a machine of this install made from it
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-dev-{v}" for v in (OLD, NEW)}
    named.clear()
    real = engine.request

    async def late(method, path, body=None, **kw):
        if method == "GET" and path.startswith("/containers/json"):
            named.add(("dev", OLD))  # a create commits while the pass lists holders
        return await real(method, path, body, **kw)

    runtime.engine = Mock(request=late)
    asyncio.run(runtime.hold_templates())
    assert f"hostbox-hold-ours-dev-{OLD}" in engine.containers
    runtime.engine = Mock(request=real)
    named.clear()
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-dev-{NEW}"}


def test_the_engines_prunes_are_counted_and_a_container_prune_wakes_the_passes():
    said = [
        {"Type": kind, "Action": "prune", "Actor": {"Attributes": {"reclaimed": "19"}}}
        for kind in ("image", "builder", "container")
    ]
    lines = [json.dumps(event).encode() + b"\n" for event in said]
    asked = []

    async def request(method, path, body=None, stream=False, **_):
        asked.append(path)
        reader = Mock(readline=lambda: asyncio.sleep(0, lines.pop(0) if lines else b""))
        return reader, Mock()

    async def run():
        runtime = DockerRuntime("ours", Mock(request=request))
        waiting = asyncio.create_task(runtime.until_pruned(60))
        await asyncio.sleep(0)
        watching = asyncio.create_task(runtime.watch_prunes(again=60))
        await asyncio.wait_for(waiting, 5)
        watching.cancel()
        return runtime

    runtime = asyncio.run(run())
    assert runtime.prunes == 2  # an image and a container prune, not the build cache
    wanted = json.loads(parse_qs(urlsplit(asked[0]).query)["filters"][0])
    assert wanted == {"type": ["container", "image", "volume"], "event": ["prune"]}


def test_a_holder_that_cannot_run_stays_and_the_pass_goes_on(caplog):
    engine = Engine(image("bare", OLD, "latest"), image("shop", NEW, "latest", NEW))
    real = engine.request

    async def request(method, path, body=None, **kw):
        if path == f"/containers/hostbox-hold-ours-bare-{OLD}/start":
            raise base.RuntimeUnavailable('exec: "sleep": not found')
        return await real(method, path, body, **kw)

    engine.request = request
    holding(engine)
    assert states(engine) == {f"hostbox-hold-ours-bare-{OLD}": "created",
                              f"hostbox-hold-ours-shop-{NEW}": "running"}  # fmt: skip
    assert "cannot start holder" in caplog.text


@pytest.mark.parametrize("during", ["create", "stop"])
def test_a_version_named_while_the_pass_awaits_the_engine_keeps_a_running_holder(
    during,
):
    """A create commits between the pass's first read and its stop, or during the
    stop itself: the store read just before the stop, or just after it, wins."""
    hold = f"hostbox-hold-ours-shop-{OLD}"
    engine = Engine(image("shop", OLD, OLD), image("shop", NEW, "latest", NEW))
    named = {("shop", OLD)}
    runtime = holding(engine, named=lambda: set(named))
    assert states(engine)[hold] == "running"
    named.clear()  # the last machine on it is deleted
    engine.images.append(image("other", NEW, "latest", NEW))
    real, at = engine.request, {"create": "/containers/create"}.get(during, hold)

    async def request(method, path, body=None, **kw):
        if method == "POST" and at in path:
            named.add(("shop", OLD))  # a create commits while the engine answers
        return await real(method, path, body, **kw)

    runtime.engine.request = engine.request = request
    asyncio.run(runtime.hold_templates())
    assert states(engine)[hold] == "running"
