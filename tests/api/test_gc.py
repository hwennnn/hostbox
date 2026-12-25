import asyncio

import pytest
from fastapi.testclient import TestClient

from hostbox.api.app import create_app
from hostbox.daemon import host_from
from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

TOKEN = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}


@pytest.fixture
def served(tmp_path):
    store = Store(tmp_path / "hostbox.sqlite3")
    caps = Capabilities(False, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    asyncio.run(runtime.ensure_disk("m_gone", 1, None))
    app = create_app(store, runtime, host_from({}), "hbo_t")
    with TestClient(app, headers=TOKEN) as client:
        yield client, runtime
    store.close()


def test_gc_with_no_kind_named_only_lists(served):
    client, runtime = served
    answer = client.post("/v1/admin/gc", json={})
    assert answer.status_code == 200, answer.text
    assert answer.json() == {
        "removed": {"disks": [], "snapshots": [], "templates": []},
        "orphans": {"disks": ["m_gone"], "snapshots": [], "templates": []},
        "orphanBytes": {"m_gone": 0},
        "kept": [],
    }
    assert len(asyncio.run(runtime.list_disks())) == 1


def test_gc_removes_an_orphan_disk(served):
    client, runtime = served
    answer = client.post("/v1/admin/gc", json={"disks": True}).json()
    assert answer["removed"]["disks"] == ["m_gone"]
    assert asyncio.run(runtime.list_disks()) == []


def test_reap_answers_the_reconcilers_half(served):
    client, _ = served
    report = client.post("/v1/admin/reap").json()
    assert report["reconciler"]["orphans"]["disks"] == ["m_gone"]
    assert report["reconciler"]["repairs"] == []
