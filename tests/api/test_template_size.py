"""A template states the vCPUs a machine made from it gets by default, and the pool
counts what the machine really holds."""

from functools import partial

import pytest
from test_exec_contract import Rig, listening

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.client.client import Client
from hostbox.daemon import host_from
from hostbox.domain.capabilities import DOCKER, Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.runtime.fake import FakeRuntime
from hostbox.runtime.firecracker import OVERHEAD_MIB

TEMPLATES = (
    Template(id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256),
    Template(
        id="desktop", version="1", digest="sha256:d", desktop=True, min_mem_mib=2048,
        vcpus=2,
    ),
)  # fmt: skip


def rig_on(store, max_vcpus: int, budget_vcpus: int):
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=TEMPLATES)
    budget = Budget(max_instances=3, mem_budget_mib=8192, vcpu_budget=budget_vcpus)
    host = Host(budget=budget, max_machine_vcpus=max_vcpus)
    return runtime, listening(partial(create_app, store, runtime, host, "hbo_t"))


@pytest.fixture
def rig(store):
    runtime, server = rig_on(store, 2, 4)
    with server as up:
        yield Rig(up, runtime, store)


def made(rig, body):
    return rig.client.settle(rig.client.create(body), 30)


def test_each_template_lists_the_vcpus_it_asks_for(rig):
    listed = rig.client.request("GET", "/v1/templates")["templates"]
    assert {x["id"]: x["vcpus"] for x in listed} == {"base": 1, "desktop": 2}


def test_a_create_without_vcpus_takes_the_templates_and_the_pool_counts_them(rig):
    desktop = made(rig, {"templateId": "desktop"})
    assert desktop["spec"] == {"vcpus": 2, "memMiB": 2048, "persistentDiskGiB": 5}
    assert made(rig, {})["spec"]["vcpus"] == 1
    instances = rig.runtime._host.instances.values()
    (spec,) = [i.spec for i in instances if i.spec.machine_id == desktop["id"]]
    assert spec.vcpus == 2
    slots = rig.client.request("GET", "/v1/pool")["slots"]
    assert slots["vcpusReserved"] == 1 + 2 + 1


def test_an_owner_who_asks_for_one_vcpu_gets_one(rig):
    assert made(rig, {"templateId": "desktop", "vcpus": 1})["spec"]["vcpus"] == 1


@pytest.mark.parametrize(("max_vcpus", "budget_vcpus"), [(1, 4), (2, 1)])
def test_a_host_that_allows_fewer_gives_what_it_allows(store, max_vcpus, budget_vcpus):
    runtime, server = rig_on(store, max_vcpus, budget_vcpus)
    with server as up:
        rig = Rig(up, runtime, store)
        body = {"templateId": "desktop", "desiredState": "stopped"}
        assert made(rig, body)["spec"]["vcpus"] == 1



@pytest.mark.parametrize("overhead", [DOCKER.overhead_mib, OVERHEAD_MIB])
def test_a_checkouts_default_pool_makes_one_default_desktop(store, overhead):
    caps = Capabilities(True, False, False, False, overhead)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=TEMPLATES)
    app = partial(create_app, store, runtime, host_from({}), "hbo_t")
    with listening(app) as up:
        client = Client(up.url, "hbo_t")
        made = client.settle(client.create({"templateId": "desktop"}), 30)
    assert made["state"] == "running"
    assert made["spec"]["memMiB"] == 2048
