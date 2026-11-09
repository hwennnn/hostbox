from functools import partial

import pytest
from test_exec_contract import Rig, listening, served

from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "db")
    yield store
    store.close()


@pytest.fixture
def fake(store):
    caps = Capabilities(True, False, False, False, 0)
    runtime = FakeRuntime(caps, store.meta.install_id)
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        rig = Rig(server, runtime, store)
        rig.seats = server.app.state.seats
        yield rig


@pytest.fixture
def docker(store, docker_runtimes):
    docker_runtimes.install_ids["api"] = store.meta.install_id
    runtime = DockerRuntime(store.meta.install_id)
    with listening(partial(served, store, runtime, DockerRuntime.digest)) as server:
        rig = Rig(server, runtime, store)
        rig.seats = server.app.state.seats
        yield rig


@pytest.fixture(params=["fake", pytest.param("docker", marks=pytest.mark.docker)])
def rig(request):
    return request.getfixturevalue(request.param)
