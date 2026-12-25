"""Each template version says what it takes and what names it, and the roots that
live with the disks count against the disk budget, but `base`'s."""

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
GIB = 2**30


def version(id, v, bytes=None):
    digest = f"sha256:{v}"
    return Template(id=id, version=v, digest=digest, desktop=False, min_mem_mib=256,
                    bytes=bytes)  # fmt: skip


LISTING = [
    version("base", "b1", 3 * GIB), version("dev", "d1", GIB // 2),
    version("dev", "d2", GIB // 2), version("dev", "d3"),
]  # fmt: skip


@pytest.fixture
def served(tmp_path, request):
    store = Store(tmp_path / "hostbox.sqlite3")
    limit, in_data = getattr(request, "param", (False, True))
    caps = Capabilities(False, False, limit, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=LISTING)
    runtime.templates_in_data = in_data
    host = host_from({"limits": {"disk_budget_gib": 2}})
    with TestClient(create_app(store, runtime, host, "hbo_t"), headers=TOKEN) as client:
        yield client, runtime
    store.close()


def made(client, ref, key, gib=1):
    body = {"templateId": ref, "desiredState": "stopped", "persistentDiskGiB": gib}
    answer = client.post("/v1/machines", json=body, headers={"Idempotency-Key": key})
    assert answer.status_code == 202, answer.text
    poll(client, answer.json()["id"], lambda op: op["state"] == "succeeded")
    return answer.json()["machineId"]


def measure(client):
    client.app.state.reconciler.measured_at = None
    assert client.post("/v1/admin/reap").status_code == 200


def test_the_listing_says_what_each_version_takes_and_what_names_it(served):
    client, _ = served
    made(client, "dev@d1", "a")
    saved = made(client, "dev@d2", "b")
    to = f"/v1/machines/{saved}/snapshots"
    snap = client.post(to, json={"name": "s"}, headers={"Idempotency-Key": "c"})
    poll(client, snap.json()["id"], lambda op: op["state"] == "succeeded")
    sure = {"X-Confirm-Delete": saved, "Idempotency-Key": "d"}
    gone = client.delete(f"/v1/machines/{saved}", headers=sure)
    poll(client, gone.json()["id"], lambda op: op["state"] == "succeeded")
    listed = {
        x["version"]: (x["bytes"], x["machines"], x["snapshots"])
        for x in client.get("/v1/templates").json()["templates"]
    }  # fmt: skip
    assert listed == {
        "b1": (3 * GIB, 0, 0), "d1": (GIB // 2, 1, 0), "d2": (GIB // 2, 0, 1),
        "d3": (None, 0, 0),
    }  # fmt: skip


def test_roots_but_base_count_and_a_full_budget_names_them(served):
    client, _ = served
    measure(client)
    disk = client.get("/v1/pool").json()["disk"]
    assert (disk["usedGiB"], disk["templatesGiB"]) == (1.0, 1.0)
    made(client, "dev@d3", "a")
    client.app.state.reconciler.disk_use["m_written"] = GIB + 1
    body, key = {"persistentDiskGiB": 1}, {"Idempotency-Key": "z"}
    answer = client.post("/v1/machines", json=body, headers=key)
    assert answer.status_code == 429, answer.text
    said = answer.json()["error"]["message"]
    assert "1.0 GiB of it template roots" in said
    assert "hostbox admin gc --templates --yes" in said
    got = client.post("/v1/admin/gc", json={"templates": True}).json()
    assert [x["version"] for x in got["removed"]["templates"]] == ["d1", "d2"]
    assert client.get("/v1/pool").json()["disk"]["templatesGiB"] == 0


@pytest.mark.parametrize("served", [(True, True)], indirect=True)
def test_where_disks_are_limited_roots_hold_their_share(served):
    client, _ = served
    measure(client)
    made(client, "dev@d3", "a")
    body, key = {"persistentDiskGiB": 1}, {"Idempotency-Key": "z"}
    answer = client.post("/v1/machines", json=body, headers=key)
    assert answer.status_code == 429, answer.text
    said = answer.json()["error"]["message"]
    assert "template roots take 1.0 GiB" in said, said


@pytest.mark.parametrize("served", [(True, False)], indirect=True)
def test_templates_kept_apart_from_the_disks_do_not_count(served):
    client, _ = served
    measure(client)
    assert client.get("/v1/pool").json()["disk"]["templatesGiB"] == 0
    made(client, "dev@d3", "a", gib=2)


def test_no_create_is_admitted_before_the_roots_are_counted(tmp_path):
    """The first look lets requests in, so the roots are counted before it."""
    import asyncio

    import httpx

    from hostbox.api.app import create_app
    from hostbox.daemon import host_from
    from hostbox.domain.capabilities import Capabilities
    from hostbox.domain.types import Template
    from hostbox.runtime.base import ImageInfo
    from hostbox.runtime.fake import FakeRuntime
    from hostbox.store.store import Store

    class SlowCleanup(FakeRuntime):
        done = False

        async def list_images(self):
            return [] if self.done else [ImageInfo("m_orphan", "old", 1)]

        async def remove_image(self, machine_id):
            self.entered.set()
            await self.release.wait()
            self.done = True

    async def run():
        store = Store(tmp_path / "db")
        root = Template(
            id="dev", version="1", digest="sha256:a", desktop=False,
            min_mem_mib=256, bytes=2 * 2**30,
        )  # fmt: skip
        caps = Capabilities(True, False, True, False, 0)
        runtime = SlowCleanup(caps, store.meta.install_id, templates=[root])
        runtime.entered, runtime.release = asyncio.Event(), asyncio.Event()
        host = host_from({"limits": {"disk_budget_gib": 2}})
        app = create_app(store, runtime, host, "hbo_t", port=0)
        heads = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:0"}
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(runtime.entered.wait(), 3)
            via = httpx.ASGITransport(app=app)
            url = "http://127.0.0.1:0"
            async with httpx.AsyncClient(transport=via, base_url=url) as client:
                body = {"templateId": "dev", "persistentDiskGiB": 1}
                body["desiredState"] = "stopped"
                keyed = heads | {"Idempotency-Key": "first"}
                answer = await client.post("/v1/machines", json=body, headers=keyed)
            runtime.release.set()
        store.close()
        return answer.status_code

    assert asyncio.run(run()) == 429
