"""`admin gc` removes a template version nothing names, but no newest and no base."""

import asyncio
from functools import partial

import pytest
from fastapi.testclient import TestClient
from test_lifecycle_contract import poll

from hostbox.api.app import create_app
from hostbox.daemon import host_from
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

TOKEN = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
VERSIONS = [("base", "b1"), ("base", "b2")] + [("dev", f"d{n}") for n in range(1, 6)]
TEMPLATES = [
    Template(id=id, version=v, digest=f"sha256:{v}", desktop=False, min_mem_mib=256)
    for id, v in VERSIONS
]
SAME = [
    Template(id=id, version=v, digest=f"sha256:{v}", desktop=False, min_mem_mib=256)
    for id, v in (("base", "aa"), ("dev", "aa"), ("other", "aa"), ("dev", "bb"))
]


@pytest.fixture
def served(tmp_path, request):
    store = Store(tmp_path / "hostbox.sqlite3")
    caps = Capabilities(False, False, False, False, 0)
    listing = getattr(request, "param", TEMPLATES)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=listing)
    app = create_app(store, runtime, host_from({}), "hbo_t")
    with TestClient(app, headers=TOKEN) as client:
        yield client, runtime
    store.close()


def made(client, ref, state, key):
    body = {"templateId": ref, "desiredState": state, "persistentDiskGiB": 1}
    answer = client.post("/v1/machines", json=body, headers={"Idempotency-Key": key})
    assert answer.status_code == 202, answer.text
    poll(client, answer.json()["id"], lambda op: op["state"] == "succeeded")
    return answer.json()["machineId"]


def listed(runtime):
    return [(x.id, x.version) for x in asyncio.run(runtime.list_templates())]


def test_gc_removes_only_versions_nothing_names(served):
    client, runtime = served
    made(client, "dev@d1", "running", "a")
    made(client, "dev@d2", "stopped", "b")
    saved = made(client, "dev@d3", "stopped", "c")
    key = {"Idempotency-Key": "d"}
    to = f"/v1/machines/{saved}/snapshots"
    snap = client.post(to, json={"name": "s"}, headers=key)
    assert snap.status_code == 202, snap.text
    poll(client, snap.json()["id"], lambda op: op["state"] == "succeeded")
    sure = {"X-Confirm-Delete": saved, "Idempotency-Key": "e"}
    gone = client.delete(f"/v1/machines/{saved}", headers=sure)
    poll(client, gone.json()["id"], lambda op: op["state"] == "succeeded")

    looked = client.post("/v1/admin/gc", json={}).json()
    assert looked["orphans"]["templates"] == ["dev@d4"]
    assert looked["removed"]["templates"] == [] and ("dev", "d4") in listed(runtime)

    got = client.post("/v1/admin/gc", json={"templates": True}).json()
    assert got["removed"]["templates"] == [{"id": "dev", "version": "d4", "bytes": 0}]
    assert got["orphans"]["templates"] == []
    assert listed(runtime) == [v for v in VERSIONS if v != ("dev", "d4")]


def test_gc_can_name_the_templates_it_removes(served):
    client, runtime = served
    answer = client.post("/v1/admin/gc", json={"templates": ["base"]}).json()
    assert answer["removed"]["templates"] == []
    answer = client.post("/v1/admin/gc", json={"templates": ["dev"]}).json()
    assert [x["version"] for x in answer["removed"]["templates"]] == [
        "d1", "d2", "d3", "d4"
    ]  # fmt: skip
    assert listed(runtime) == [("base", "b1"), ("base", "b2"), ("dev", "d5")]


@pytest.mark.parametrize("served", [SAME], indirect=True)
def test_one_root_under_two_ids_is_two_versions_named_apart(served):
    client, runtime = served
    made(client, "base", "stopped", "a")
    made(client, "other@aa", "running", "b")
    [booted] = [i.spec for i in runtime._host.instances.values()]
    assert (booted.template_id, booted.template_digest) == ("other", "sha256:aa")
    got = client.post("/v1/admin/gc", json={"templates": ["dev"]}).json()
    assert got["removed"]["templates"] == [{"id": "dev", "version": "aa", "bytes": 0}]
    assert listed(runtime) == [("base", "aa"), ("other", "aa"), ("dev", "bb")]


def test_a_create_that_names_a_version_being_removed_is_refused(served):
    client, runtime = served
    removing, answers = runtime.remove_template, []

    async def remove_template(id, digest):
        if not answers:  # a create that comes while the first removal runs
            body = {"templateId": "dev@d1", "desiredState": "stopped"}
            key = {"Idempotency-Key": "a"}
            sent = partial(client.post, "/v1/machines", json=body, headers=key)
            answers.append(await asyncio.to_thread(sent))
        return await removing(id, digest)

    runtime.remove_template = remove_template
    assert client.post("/v1/admin/gc", json={"templates": True}).status_code == 200
    [refused] = answers
    assert refused.status_code == 404, refused.text
    assert "dev@d1" in refused.json()["error"]["message"]
    assert client.get("/v1/machines").json()["machines"] == []


EARLIER = [
    *TEMPLATES[:3],
    Template(id="dev", version="e1", digest="sha256:e1", desktop=False,
             min_mem_mib=256, before_install=True),
    *TEMPLATES[3:],
]  # fmt: skip


@pytest.mark.parametrize("served", [EARLIER], indirect=True)
def test_a_version_from_before_the_install_is_listed_marked_and_never_offered(served):
    client, runtime = served
    marked = {
        x["version"]: x["beforeInstall"]
        for x in client.get("/v1/templates").json()["templates"]
    }  # fmt: skip
    assert marked["e1"] is True and marked["d1"] is False
    assert "dev@e1" not in client.post("/v1/admin/gc", json={}).json()["orphans"][
        "templates"
    ]
    got = client.post("/v1/admin/gc", json={"templates": True}).json()
    assert "e1" not in [x["version"] for x in got["removed"]["templates"]]
    assert ("dev", "e1") in listed(runtime)
    made(client, "dev@e1", "stopped", "a")  # still usable by its version
