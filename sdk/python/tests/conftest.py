from functools import partial

import pytest
from hostbox_sdk import Hostbox
from test_exec_contract import listening, served

from hostbox.domain.capabilities import Capabilities
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store


@pytest.fixture
def server(tmp_path):
    store = Store(tmp_path / "db")
    runtime = FakeRuntime(Capabilities(True, False, False, False, 0), "sdk")
    with listening(partial(served, store, runtime, "sha256:b")) as server:
        yield server
    store.close()


@pytest.fixture
def hb(server, monkeypatch):
    monkeypatch.setenv("HOSTBOX_URL", server.url)
    monkeypatch.setenv("HOSTBOX_TOKEN", " hbo_t\n")
    with Hostbox() as hb:
        yield hb
