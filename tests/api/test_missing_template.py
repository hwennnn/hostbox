"""A create that names a template the host lacks says why and names the command that
works on this host's runtime, and never one that cannot."""

from functools import partial

import pytest
from test_exec_contract import listening

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.api.routes import not_here
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import SOURCES, Budget, Template
from hostbox.runtime.fake import FakeRuntime

BASE = Template(
    id="base", version="1", digest="sha256:b", desktop=False, min_mem_mib=256
)


@pytest.mark.parametrize("name", SOURCES)
def test_a_create_on_a_template_not_built_names_the_build(store, name):
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id, templates=(BASE,))
    host = Host(budget=Budget(max_instances=3, mem_budget_mib=8192, vcpu_budget=4))
    with listening(partial(create_app, store, runtime, host, "hbo_t")) as up:
        with pytest.raises(HostboxError) as refused:
            Client(up.url, "hbo_t").create({"templateId": name})
    assert (refused.value.status, refused.value.code) == (404, "not_found")
    said = refused.value.message
    assert f"run hostbox template build {name} on the host" in said
    assert "template install" not in said


def test_only_what_the_release_carries_built_is_installed():
    assert not_here("base", "docker").endswith("run hostbox template install base")
    assert not_here("base@abc", "firecracker").endswith("template install base")


@pytest.mark.parametrize("name", SOURCES)
def test_firecracker_names_the_build_on_the_host(name):
    said = not_here(name, "firecracker")
    assert f"sudo hostbox template build {name} on the host, with Docker" in said
    assert "checkout" not in said and "template install" not in said


@pytest.mark.parametrize("kind", ["docker", "firecracker", "fake"])
def test_a_template_hostbox_has_no_sources_for_names_the_dockerfile_way(kind):
    said = not_here("shop", kind)
    assert "hostbox template build shop --dockerfile PATH" in said
    assert "template install" not in said
