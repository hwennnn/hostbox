"""A machine keeps the template version it was made from, and the API, `hostbox ls`,
MCP, and `hostbox doctor` say which machines run one older than the newest."""

import asyncio
import json
from argparse import Namespace

import pytest
from fastapi.testclient import TestClient
from test_lifecycle_contract import poll
from test_template_use import version

from hostbox.api.app import create_app
from hostbox.cli import commands, doctor
from hostbox.client.client import Client
from hostbox.daemon import host_from
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Template
from hostbox.mcp import tools
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

TOKEN = {"Authorization": "Bearer hbo_t", "Host": "127.0.0.1:8817"}
KEPT = Template(id="dev", version="d0", digest="sha256:d0", desktop=False,
                min_mem_mib=256, before_install=True)  # fmt: skip
LISTING = [version("base", "b1"), KEPT, version("dev", "d1"), version("dev", "d2"),
           version("solo", "s1")]  # fmt: skip


@pytest.fixture
def served(tmp_path):
    store = Store(tmp_path / "hostbox.sqlite3")
    caps = Capabilities(False, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=list(LISTING))
    app = create_app(store, runtime, host_from({}), "hbo_t")
    with TestClient(app, headers=TOKEN) as client:
        yield client, runtime
    store.close()


def made(client, ref, name):
    body = {"templateId": ref, "name": name, "desiredState": "stopped"}
    answer = client.post("/v1/machines", json=body, headers={"Idempotency-Key": name})
    assert answer.status_code == 202, answer.text
    poll(client, answer.json()["id"], lambda op: op["state"] == "succeeded")


def owner(client):
    return Client("http://127.0.0.1:8817", "hbo_t", transport=client._transport)


def test_an_older_version_is_marked_everywhere(served, monkeypatch, capsys):
    client, runtime = served
    for ref, name in (("dev@d1", "old"), ("dev", "new"), ("dev@d0", "kept"),
                      ("solo", "alone")):  # fmt: skip
        made(client, ref, name)
    runtime.templates.append(version("dev", "d3"))
    client.get("/v1/templates")  # a build's reclaim reads it, as the tick does
    newer = {"old": "d3", "new": "d3", "kept": None, "alone": None}

    listed = client.get("/v1/machines").json()["machines"]
    assert {m["name"]: m["template"]["newerVersion"] for m in listed} == newer
    assert client.get("/v1/machines/kept").json()["template"]["newerVersion"] is None
    via_mcp = tools.list_machines(owner(client), {})["machines"]
    assert {m["name"]: m["template"]["newerVersion"] for m in via_mcp} == newer

    asked = Namespace(state=None, meta=None, json=False)
    commands.ls(owner(client), asked)
    out = capsys.readouterr().out
    shown = {line.split()[0]: line for line in out.splitlines() if line}
    assert "dev@d1 (older)" in shown["old"] and "dev@d2 (older)" in shown["new"]
    assert "older" not in shown["kept"] + shown["alone"]
    assert "(older): a newer version of its template is on this host" in out
    commands.ls(owner(client), Namespace(state=None, meta=None, json=True))
    rows = json.loads(capsys.readouterr().out)["machines"]
    assert {m["name"]: m["template"]["newerVersion"] for m in rows} == newer

    monkeypatch.setattr(doctor, "owner", lambda box: owner(client))
    doctor.run(None, Namespace(isolation=False, json=False))
    said = " ".join(capsys.readouterr().out.split())
    assert "2 machines run an older version of their template: new, old" in said
    assert "hostbox ls marks each" in said
    assert "hostbox create --snapshot" in said and "/data" in said


def test_a_copy_of_its_disk_moves_to_the_newest_version(served):
    client, runtime = served
    made(client, "dev@d1", "old")
    runtime.templates.append(version("dev", "d3"))
    saved = client.post("/v1/machines/old/snapshots", json={"name": "s"},
                        headers={"Idempotency-Key": "s"})  # fmt: skip
    poll(client, saved.json()["id"], lambda op: op["state"] == "succeeded")
    made_from = {"snapshotId": "s", "templateId": "dev", "name": "moved"}
    key = {"Idempotency-Key": "m"}
    answer = client.post("/v1/machines", json=made_from, headers=key)
    poll(client, answer.json()["id"], lambda op: op["state"] == "succeeded")
    moved = client.get("/v1/machines/moved").json()
    assert moved["template"] | {"digest": None} == {
        "id": "dev", "version": "d3", "digest": None, "newerVersion": None,
    }  # fmt: skip
    assert moved["snapshotId"] == saved.json()["snapshotId"]


def test_reads_of_machines_never_wait_on_the_engine(served):
    client, runtime = served
    made(client, "dev@d1", "old")
    runtime.templates.append(version("dev", "d3"))
    assert client.get("/v1/templates").status_code == 200  # as a build's reclaim does

    asked = []

    async def hung():
        asked.append("a listing")  # on entry: a read that waits with a timeout shows
        await asyncio.sleep(30)
        raise RuntimeUnavailable("the engine does not answer")

    runtime.list_templates = hung
    for path in ("/v1/machines", "/v1/machines/old"):
        answer = client.get(path).json()
        assert asked == [], f"{path} asked the engine for its templates"
        one = answer["machines"][0] if "machines" in answer else answer
        assert one["template"]["newerVersion"] == "d3"


def test_a_version_gone_from_the_host_is_not_older(served, monkeypatch, capsys):
    client, runtime = served
    made(client, "solo", "alone")
    runtime.templates.remove(version("solo", "s1"))
    runtime.templates.append(version("solo", "s2"))
    listed = client.get("/v1/templates").json()["templates"]
    assert [x["version"] for x in listed if x["id"] == "solo"] == ["s2"]
    assert client.get("/v1/machines/alone").json()["template"]["newerVersion"] is None

    monkeypatch.setattr(doctor, "owner", lambda box: owner(client))
    doctor.run(None, Namespace(isolation=False, json=False))
    said = " ".join(capsys.readouterr().out.split())
    assert "older version" not in said
    assert "1 machine runs a version of its template that is no longer on this " \
        "host: alone" in said
