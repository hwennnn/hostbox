"""A create on Docker reads the one version it names by its tag, not the engine's
image list, whose cost grows with every image on the engine; and it chooses what the
listing would have chosen, whatever was built, retagged, or removed before it."""

import asyncio
import json
from itertools import count
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from fastapi.testclient import TestClient

from hostbox.api.app import create_app
from hostbox.api.routes import chosen, not_here
from hostbox.api.wire import newer_version
from hostbox.daemon import host_from
from hostbox.egress import docker as egress
from hostbox.runtime.docker import TEMPLATE, DockerRuntime
from hostbox.store.store import Store

TOKEN = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
LIST = "/images/json"
LATEST = "/images/hostbox-template-base:latest/json"


def image(v, *tags, labels=None):
    """Version `v * 12`, tagged `hostbox-template-base:<tag>`, built in the order of
    `v`; `v` alone among the tags stands for its own version tag."""
    labels = {TEMPLATE: "base"} if labels is None else labels
    tags = [t if ":" in t else f"hostbox-template-base:{v * 12 if t == v else t}"
            for t in tags]  # fmt: skip
    return {"Id": f"sha256:{v * 64}", "RepoTags": tags, "Labels": labels,
            "Created": int(v, 16), "Size": 7}  # fmt: skip


class Engine:
    def __init__(self, *images):
        self.images, self.calls = list(images), []

    async def request(self, method, path, body=None, **_):
        url = urlsplit(path)
        self.calls.append(unquote(url.path))
        assert method == "GET"
        if url.path == LIST:
            keys = json.loads(parse_qs(url.query)["filters"][0])["label"]
            return 200, [x for x in self.images if x["RepoTags"]
                         and all(k in x["Labels"] for k in keys)]  # fmt: skip
        name = unquote(url.path).removeprefix("/images/").removesuffix("/json")
        for x in self.images:
            if name in x["RepoTags"] or name == x["Id"]:
                config = {"Labels": x["Labels"] or None}
                shown = {k: x[k] for k in ("Id", "RepoTags", "Size")}
                return 200, shown | {"Created": "2026-11-30", "Config": config}
        return 404, {"message": f"No such image: {name}"}


@pytest.fixture
def served(tmp_path):
    store, engine = Store(tmp_path / "hostbox.sqlite3"), Engine()
    app = create_app(store, DockerRuntime("ours", engine), host_from({}), "hbo_t")
    app.state.reconciler.first_look.set()  # no lifespan: the engine is a stand-in
    keys = count()

    def create(ref):
        body = {"templateId": ref, "desiredState": "stopped"}
        key = {"Idempotency-Key": f"k{next(keys)}"}
        return client.post("/v1/machines", json=body, headers=key)

    client = TestClient(app, headers=TOKEN)
    yield engine, create, client
    store.close()


def asked(engine):
    """The image calls, leaving out the converger's reads of the image by its id."""
    return sorted(c for c in engine.calls if c == LIST or "hostbox-template-" in c)


def test_a_create_reads_one_image_and_lists_none(served):
    engine, create, _ = served
    engine.images = [image("1", "1"), image("2", "2", "latest")]
    assert create("base").status_code == 202  # the first fills the listing held
    engine.calls.clear()
    assert create("base").status_code == 202
    assert asked(engine) == [LATEST]
    engine.calls.clear()
    assert create("base@" + "1" * 12).status_code == 202
    assert asked(engine) == [f"/images/hostbox-template-base:{'1' * 12}/json",
                                    LATEST]  # fmt: skip


V1, V2 = image("1", "1"), image("2", "2")
L1, L2 = image("1", "1", "latest"), image("2", "2", "latest")
HELD, HOSTS = [V1, L2], {TEMPLATE: "base", egress.HOSTS: "nope"}
CASES = {
    "several versions": (HELD, HELD),
    "built a moment ago": ([L1], HELD),
    "the newest removed": (HELD, [L1]),
    "every version removed": (HELD, []),
    "latest moved back": (HELD, [L1, V2]),
    "a version tag moved": (HELD, [image("3", "1"), L2]),
    "latest forged without a label": (HELD, [V1, V2, image("9", "latest", labels={})]),
    "latest labelled another template": (
        HELD, [V1, V2, image("9", "latest", labels={TEMPLATE: "dev"})]
    ),
    "latest also another template's": (HELD, [V1, V2, image(
        "9", "latest", "hostbox-template-dev:latest", labels={TEMPLATE: "dev"}
    )]),
    "latest with a label no template has": (
        HELD, [V1, V2, image("9", "9", "latest", labels=HOSTS)]
    ),
    "no version tagged latest": (HELD, [V1, V2]),
    "only latest names a version": ([V1, V2], [V1, image("3", "latest")]),
}  # fmt: skip
REFS = ["base", "base@" + "1" * 12, "base@" + "2" * 12, "base@" + "3" * 12,
        "base@nope", "base@" + "9" * 12, "dev", "Base", "../x"]  # fmt: skip


@pytest.mark.parametrize("case", CASES)
def test_a_create_chooses_what_the_listing_would(served, case):
    """The listing held is from before the change, as a create a moment after a build,
    a retag, or a removal finds it, and each create chooses what a listing made now
    would choose, or is refused in the same words."""
    engine, create, client = served
    before, after = CASES[case]
    for ref in REFS:
        engine.images = before
        assert client.get("/v1/templates").status_code == 200
        engine.images = after
        listing = DockerRuntime("ours", Engine(*after)).list_templates()
        listed = tuple(asyncio.run(listing))
        answer = create(ref)
        try:
            want = chosen(listed, ref, "docker")
        except Exception:
            assert answer.status_code == 404, (ref, answer.text)
            said = answer.json()["error"]
            refused = ("not_found", not_here(ref, "docker"))
            assert (said["code"], said["message"]) == refused
            assert said["requestId"]
            continue
        assert answer.status_code == 202, (ref, answer.text)
        got = client.get(f"/v1/machines/{answer.json()['machineId']}").json()
        state = type("State", (), {"templates": listed})
        on = {"template_id": want.id, "template_version": want.version}
        machine = type("Machine", (), on)
        assert got["template"] == {
            "id": want.id,
            "version": want.version,
            "digest": want.digest,
            "newerVersion": newer_version(state, machine),
        }, ref


@pytest.mark.parametrize("case", CASES)
def test_the_lookup_alone_finds_only_what_the_listing_would(case):
    """Before any agreement with the listing held: the inspect checks the tag, the
    label, and each label the listing checks, so a forged or moved tag finds nothing."""
    runtime = DockerRuntime("ours", Engine(*CASES[case][1]))
    listed = tuple(asyncio.run(runtime.list_templates()))
    for ref in REFS:
        id, _, version = ref.partition("@")
        found = asyncio.run(runtime.find_template(id, version))
        if found is not None:
            assert found == chosen(listed, ref, "docker"), ref


def test_a_snapshot_renamed_under_the_lookup_is_looked_up_again(served):
    """The name went to a snapshot of a template whose tag is gone while the create
    read the first one's image: the create refuses it, as a listing would."""
    from dataclasses import replace
    from datetime import UTC, datetime

    from hostbox.domain.types import Snapshot, SnapshotState

    engine, _, client = served
    store = client.app.state.store
    dev = image("2", "hostbox-template-dev:latest", labels={TEMPLATE: "dev"})
    engine.images = [image("1", "1", "latest"), dev]
    client.get("/v1/templates")
    first = Snapshot(
        id="s_old", name="saved", machine_id="m_source", template_id="base",
        template_version="1" * 12, disk_gib=1, size_bytes=0,
        state=SnapshotState.READY, created_at=datetime.now(UTC),
    )  # fmt: skip
    asyncio.run(store.write(lambda tx: tx.insert_snapshot(first)))
    dev["RepoTags"] = ["kept:latest"]  # the image stays, no template tag names it
    served_once, swapped = engine.request, []

    async def request(method, path, **kw):
        answer = await served_once(method, path, **kw)
        if not swapped:
            swapped.append(1)

            def swap(tx):
                tx.drop_snapshot("s_old")
                second = replace(first, id="s_new", template_id="dev",
                                 template_version="2" * 12)  # fmt: skip
                tx.insert_snapshot(second)

            await store.write(swap)
        return answer

    engine.request = request
    body = {"snapshotId": "saved", "desiredState": "stopped"}
    answer = client.post("/v1/machines", json=body, headers={"Idempotency-Key": "r"})
    assert (answer.status_code, swapped) == (404, [1]), answer.text
    assert client.get("/v1/machines").json()["machines"] == []


def test_an_inspect_that_fails_takes_the_other_with_it():
    from types import SimpleNamespace

    from hostbox.api import routes
    from hostbox.runtime.base import RuntimeUnavailable

    async def run():
        started = asyncio.Event()

        async def find(id, version):
            if not version:
                await started.wait()
                raise RuntimeUnavailable("the engine is away")
            started.set()
            await asyncio.Event().wait()

        async def none():
            return []

        runtime = SimpleNamespace(find_template=find, list_templates=none)
        state = SimpleNamespace(runtime=runtime, templates=(), templates_at=0.0)
        before = asyncio.all_tasks()
        await routes.templates_for(state, "base@" + "1" * 12)
        return asyncio.all_tasks() - before

    assert asyncio.run(run()) == set()
