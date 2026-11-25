import asyncio
import json
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from hostbox.runtime.docker import HOLD, INSTALL, TEMPLATE, DockerRuntime

OLD, NEW = "a" * 12, "b" * 12


def image(template_id, version, *tags):
    return {
        "Id": f"sha256:{version}{'0' * 52}", "Labels": {TEMPLATE: template_id},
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
        if url.path == "/containers/create":
            refs = {ref for x in self.images for ref in (x["Id"], *x["RepoTags"])}
            if body["Image"] not in refs:
                return 404, {"message": f"No such image: {body['Image']}"}
            name = query["name"][0]
            if name in self.taken:
                return 409, {"message": f"the name /{name} is already in use"}
            self.containers[name] = {"Id": name, "Names": [f"/{name}"], "Body": body}
            self.containers[name]["Labels"] = body["Labels"]
            return 201, {"Id": name}
        if method == "DELETE":
            self.containers.pop(url.path.split("/")[2])
            return 204, None
        return 200, {"Volumes": []} if url.path == "/volumes" else []


def holding(engine, only=lambda template_id: True):
    runtime = DockerRuntime("ours", Mock(request=engine.request), holding=only)
    asyncio.run(runtime.hold_templates())
    return runtime


def test_each_listed_version_gets_a_holder_that_comes_back_when_removed():
    engine = Engine(image("base", OLD, OLD), image("base", NEW, "latest", NEW))
    runtime = holding(engine)
    assert set(engine.containers) == {f"hostbox-hold-ours-base-{v}" for v in (OLD, NEW)}
    body = engine.containers[f"hostbox-hold-ours-base-{OLD}"]["Body"]
    assert body["Image"] == f"hostbox-template-base:{OLD}"
    assert body["Entrypoint"] == ["/usr/local/bin/hostbox-init"]
    assert body["HostConfig"] == {"NetworkMode": "none"}
    assert body["Labels"] == {INSTALL: "ours", HOLD: "base"}
    assert not any(path.endswith("/start") for _, path in engine.calls)
    engine.containers.clear()  # docker container prune
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-base-{v}" for v in (OLD, NEW)}


def test_a_built_versions_holder_goes_once_nothing_lists_the_version():
    engine = Engine(image("shop", OLD, OLD), image("shop", NEW, "latest", NEW))
    runtime = holding(engine)
    engine.images[0]["RepoTags"] = []  # its tag removed by hand
    asyncio.run(runtime.hold_templates())
    assert set(engine.containers) == {f"hostbox-hold-ours-shop-{NEW}"}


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
    assert not engine.containers and len(engine.calls) == 3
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
