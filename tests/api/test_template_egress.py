from functools import partial

import pytest
from test_agent_tokens import DENIED, ask, mint, said
from test_exec_contract import Rig, listening

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.runtime import base
from hostbox.runtime.fake import FakeRuntime

AGENT = ("api.anthropic.com", "pypi.org")
TEMPLATES = (
    Template(id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256),
    Template(
        id="agent", version="1", digest="sha256:a", desktop=False, min_mem_mib=256,
        egress_hosts=AGENT,
    ),
)  # fmt: skip


@pytest.fixture
def rig(store):
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=TEMPLATES)
    budget = Budget(max_instances=5, mem_budget_mib=4096, vcpu_budget=5)
    host = Host(budget=budget)
    with listening(partial(create_app, store, runtime, host, "hbo_t")) as server:
        yield Rig(server, runtime, store)


def made(rig, client, body):
    answer = ask(client, "POST", "/v1/machines", body)
    assert answer.status_code == 202, answer.text
    return client.settle(answer.json(), 30)


def test_each_template_lists_its_egress_hosts(rig):
    listed = rig.client.request("GET", "/v1/templates")["templates"]
    assert [x["egressHosts"] for x in listed] == [[], list(AGENT)]


def test_an_allowlist_with_no_hosts_reaches_the_templates(rig):
    body = {"templateId": "agent", "egress": {"mode": "allowlist"}}
    machine = made(rig, rig.client, body)
    assert machine["egress"] == {"mode": "allowlist", "hosts": list(AGENT)}
    instances = rig.runtime._host.instances.values()
    (spec,) = [i.spec for i in instances if i.spec.machine_id == machine["id"]]
    assert spec.network == base.ProxyOnly(AGENT, ())


def test_the_machines_hosts_add_to_the_templates_once(rig):
    hosts = ["example.com", "pypi.org"]
    body = {"templateId": "agent", "egress": {"mode": "allowlist", "hosts": hosts}}
    machine = made(rig, rig.client, body)
    assert machine["egress"]["hosts"] == [*AGENT, "example.com"]


def test_no_egress_takes_no_template_host(rig):
    machine = made(rig, rig.client, {"templateId": "agent"})
    assert machine["egress"] == {"mode": "none", "hosts": []}


def test_an_own_token_adds_no_host_beyond_the_templates(rig):
    client = mint(rig, "a")
    inside = {"mode": "allowlist", "hosts": ["pypi.org"]}
    machine = made(rig, client, {"templateId": "agent", "egress": inside})
    assert machine["egress"]["hosts"] == list(AGENT)
    for template, host in (("agent", "example.com"), ("base", "pypi.org")):
        beyond = {"mode": "allowlist", "hosts": [host]}
        body = {"templateId": template, "egress": beyond}
        assert said(ask(client, "POST", "/v1/machines", body)) == DENIED, template


def test_the_templates_hosts_and_the_hosts_sent_stay_within_64(rig):
    extra = [f"h{n}.example.com" for n in range(64)]
    over = {"templateId": "agent", "egress": {"mode": "allowlist", "hosts": extra}}
    answer = ask(rig.client, "POST", "/v1/machines", over)
    assert said(answer) == (400, "bad_request") and "64" in answer.text
    fits = {"templateId": "agent", "egress": {"mode": "allowlist", "hosts": extra[:62]}}
    assert len(made(rig, rig.client, fits)["egress"]["hosts"]) == 64


def test_a_template_label_with_a_name_that_is_not_a_host_is_not_a_template():
    import json

    from hostbox.egress import docker as egress
    from hostbox.runtime.docker import _egress_hosts

    for bad in ([""], ["not a hostname"], ["*.example.com"], ["Upper.example"]):
        assert _egress_hosts({egress.HOSTS: json.dumps(bad)}) is None, bad
    assert _egress_hosts({egress.HOSTS: json.dumps(list(AGENT))}) == AGENT


def test_a_patch_keeps_the_templates_hosts_and_its_limits(rig):
    client = mint(rig, "a")
    inside = {"mode": "allowlist", "hosts": ["pypi.org"]}
    machine = made(rig, client, {"templateId": "agent", "egress": inside})
    path = f"/v1/machines/{machine['id']}"
    owner = {"egress": {"mode": "allowlist", "hosts": ["example.com"]}}
    patched = ask(rig.client, "PATCH", path, owner, ref="p1")
    assert patched.status_code == 200, patched.text
    assert patched.json()["egress"]["hosts"] == [*AGENT, "example.com"]
    assert said(ask(client, "PATCH", path, owner, ref="p2")) == DENIED
    extra = {"egress": {"mode": "allowlist", "hosts": [f"h{n}.ex" for n in range(64)]}}
    answer = ask(rig.client, "PATCH", path, extra, ref="p3")
    assert said(answer) == (400, "bad_request") and "64" in answer.text
