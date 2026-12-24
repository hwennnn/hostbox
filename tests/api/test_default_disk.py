"""A create that names no disk size takes the default capped to what the disk budget
can still give, never below 1 GiB, so the first desktop made with defaults works on a
small host. A size the caller names stays exact and is refused where it does not fit."""

import time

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
DESKTOP = Template(id="desktop", version="1", digest="sha256:d", desktop=True,
                   min_mem_mib=256, bytes=int(1.2 * GIB))  # fmt: skip


@pytest.fixture
def served(tmp_path, request):
    limited, budget = getattr(request, "param", (True, 5))
    store = Store(tmp_path / "hostbox.sqlite3")
    runtime = FakeRuntime(Capabilities(False, False, limited, False, 0),
                          store.meta.install_id, templates=[DESKTOP])  # fmt: skip
    runtime.templates_in_data = True
    host = host_from({"limits": {"disk_budget_gib": budget}})
    with TestClient(create_app(store, runtime, host, "hbo_t"), headers=TOKEN) as client:
        client.app.state.reconciler.measured_at = None
        assert client.post("/v1/admin/reap").status_code == 200
        yield client
    store.close()


def create(client, key, **body):
    body = {"templateId": "desktop", "desiredState": "stopped"} | body
    return client.post("/v1/machines", json=body, headers={"Idempotency-Key": key})


def disk_of(client, answer):
    assert answer.status_code == 202, answer.text
    poll(client, answer.json()["id"], lambda op: op["state"] == "succeeded")
    machine = client.get(f"/v1/machines/{answer.json()['machineId']}").json()
    return machine["spec"]["persistentDiskGiB"]


def test_a_default_desktop_takes_what_the_budget_can_still_give(served):
    """5 GiB less the desktop's 1.2 GiB root leaves 3 whole GiB, and then 0.8 GiB,
    under the 1 GiB floor."""
    assert disk_of(served, create(served, "a")) == 3
    refused = create(served, "b")
    assert refused.status_code == 429, refused.text
    said = refused.json()["error"]["message"]
    assert said.endswith("this needs 1 GiB more; delete a machine or a snapshot"), said


@pytest.mark.parametrize("served", [(True, 8)], indirect=True)
def test_the_next_default_takes_what_is_left(served):
    assert disk_of(served, create(served, "a")) == 5
    assert disk_of(served, create(served, "b")) == 1


def test_a_size_the_caller_names_stays_exact(served):
    refused = create(served, "a", persistentDiskGiB=5)
    assert refused.status_code == 429, refused.text
    assert "this needs 5 GiB more" in refused.json()["error"]["message"]
    assert disk_of(served, create(served, "b", persistentDiskGiB=2)) == 2


@pytest.mark.parametrize("served", [(True, 40)], indirect=True)
def test_a_roomy_budget_gives_the_default(served):
    assert disk_of(served, create(served, "a")) == 5


@pytest.mark.parametrize("served", [(False, 5)], indirect=True)
def test_where_disks_are_not_limited_a_new_disk_holds_nothing(served):
    assert disk_of(served, create(served, "a")) == 5
    assert disk_of(served, create(served, "b")) == 5


@pytest.mark.parametrize("served", [(False, 3)], indirect=True)
def test_the_default_is_never_more_than_the_budget(served):
    assert disk_of(served, create(served, "a")) == 3


def test_the_cli_says_when_a_default_disk_got_less(capsys):
    from hostbox.cli.commands import create
    from hostbox.cli.parser import build
    from hostbox.client.client import Client

    class Answering(Client):
        def create(self, body):
            return {"type": "create", "id": "op", "state": "queued", "machineId": "m1"}

        def request(self, method, path, **kwargs):
            assert (method, path) == ("GET", "/v1/operations/op")
            machine = {
                "id": "m1", "name": "m", "state": "running",
                "spec": {"persistentDiskGiB": 3},
            }
            return {
                "id": "op", "type": "create", "state": "succeeded",
                "machineId": "m1", "machine": machine,
            }

    for argv, said in ((["create"], True), (["create", "--disk-gib", "3"], False)):
        create(Answering("http://127.0.0.1", None), build().parse_args(argv))
        out, err = capsys.readouterr()
        assert out == "m running\n"
        assert ("its disk is 3 GiB, under the default 5 GiB" in err) is said, err


def test_a_batch_that_names_no_size_takes_the_default_as_a_create_does(served):
    sent = served.post("/v1/runs", headers={"Idempotency-Key": "r"}, json={
        "templateId": "desktop", "argv": ["true"], "inputs": [{}],
    })  # fmt: skip
    assert sent.status_code == 202, sent.text
    for _ in range(300):
        batch = served.get(f"/v1/runs/{sent.json()['id']}").json()
        if batch["state"] == "ended":
            break
        time.sleep(0.02)
    (run,) = batch["runs"]
    assert run["state"] == "exited", run["error"]


def test_a_size_above_the_whole_budget_is_not_allowed(served):
    refused = create(served, "a", persistentDiskGiB=6)
    assert refused.status_code == 400, refused.text
    error = refused.json()["error"]
    assert error["code"] == "spec_not_allowed"
    assert error["message"] == "persistentDiskGiB is 6; this host allows at most 5"


def test_the_cli_says_so_without_waiting_too(capsys):
    from hostbox.cli.commands import create
    from hostbox.cli.parser import build

    class Answering:
        def create(self, body):
            return {"type": "create", "id": "op", "state": "queued", "machineId": "m1"}

        def machine(self, machine):
            assert machine == "m1"
            return {"name": "m", "state": "stopped", "spec": {"persistentDiskGiB": 3}}

    create(Answering(), build().parse_args(["create", "--no-wait"]))
    out, err = capsys.readouterr()
    assert out == "create op queued\n"
    assert "its disk is 3 GiB, under the default 5 GiB" in err, err
