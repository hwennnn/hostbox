import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import hostbox
from hostbox.daemon import CannotStart, started_runtime
from hostbox.runtime import base
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.firecracker import FirecrackerRuntime
from hostbox.runtime.uid_claims import RANGE_SIZE, STRIDE, UidBlock, configured

BLOCK, CONFIG = UidBlock(3_000_000, 10_000_000), {"guests": {"first_uid": 3_000_000}}
DEFAULT = re.compile(r"\b(200_?000|10_?000_?000)\b")


class NoDisks:
    async def request(self, method, path, body=None, **_):
        return 200, {"Volumes": []}


def test_only_the_config_reader_holds_the_default():
    for path in Path(hostbox.__file__).parent.rglob("*.py"):
        text = path.read_text()
        assert path.name == "uid_claims.py" or not DEFAULT.search(text)
        assert path.name in ("uid_claims.py", "uids.py") or "UidBlock(" not in text
    assert configured(CONFIG) == BLOCK


def test_every_uid_either_runtime_can_take_is_in_the_block():
    ranges = list(BLOCK.disk_ranges())
    microvms = list(BLOCK.microvm_uids())
    assert len(ranges) == BLOCK.count // STRIDE - 1
    assert min(ranges) > BLOCK.first and min(microvms) > BLOCK.first
    assert max(max(ranges) + RANGE_SIZE - 1, max(microvms)) == BLOCK.last


def test_the_daemon_hands_each_runtime_the_configured_block(monkeypatch):
    monkeypatch.setattr(DockerRuntime, "version", AsyncMock(return_value="29.9.2"))
    assert started_runtime("docker", CONFIG, "ours")[0].uids == BLOCK
    assert started_runtime("docker", {}, "ours")[0].uids == configured({})

    def made(*args, uids, **kwargs):
        raise base.RuntimeUnavailable(f"given {uids}")

    monkeypatch.setattr("hostbox.daemon.FirecrackerRuntime", made)
    with pytest.raises(CannotStart, match=re.escape(f"given {BLOCK}")):
        started_runtime("firecracker", CONFIG, "ours")


def test_each_runtime_takes_its_uids_from_its_block(tmp_path):
    docker = DockerRuntime("ours", NoDisks(), uids=BLOCK)
    assert asyncio.run(docker._free_uid()) == 3_001_000
    assert docker._proxy_uid() == 3_000_003
    runtime = FirecrackerRuntime("ours", tmp_path, "true", "true", uids=BLOCK)
    assert runtime._claim_uid("m-a") == 3_000_003
    assert runtime._claim_proxy_uid() == 3_000_004


def test_a_uid_past_the_reservation_is_refused(tmp_path):
    runtime = DockerRuntime("ours", NoDisks(), uids=UidBlock(3_000_000, STRIDE))
    with pytest.raises(base.RuntimeUnavailable, match="no guest uid"):
        asyncio.run(runtime._free_uid())
    runtime = FirecrackerRuntime("ours", tmp_path, "true", "true", uids=UidBlock(0, 0))
    with pytest.raises(base.RuntimeUnavailable, match="no guest uid"):
        runtime._claim_uid("m-a")
