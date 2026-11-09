import asyncio
import inspect
import re

import pytest

from hostbox.host.uids import ROW
from hostbox.runtime import base, docker, firecracker, uid_claims
from hostbox.runtime.docker import DockerRuntime
from hostbox.runtime.firecracker import FirecrackerRuntime
from hostbox.runtime.uid_claims import RANGE_SIZE, UID_COUNT, UID_FLOOR, UID_STRIDE


class NoDisks:
    async def request(self, method, path, body=None, **_):
        return 200, {"Volumes": []}


def test_both_runtimes_share_one_floor():
    assert ROW == f"hostbox:{UID_FLOOR}:{UID_COUNT}"
    assert docker.UID_FLOOR is UID_FLOOR
    for runtime in (docker, firecracker):
        assert not re.search(r"\b200_?000\b", inspect.getsource(runtime))


def test_every_uid_either_runtime_can_take_is_in_the_reservation():
    ranges = list(uid_claims.disk_ranges())
    microvms = list(uid_claims.microvm_uids())
    assert len(ranges) == UID_COUNT // UID_STRIDE - 1
    assert min(ranges) > UID_FLOOR and min(microvms) > UID_FLOOR
    last = max(max(ranges) + RANGE_SIZE - 1, max(microvms))
    assert last == UID_FLOOR + UID_COUNT - 1


def test_a_disk_past_the_reservation_is_refused(monkeypatch):
    monkeypatch.setattr(uid_claims, "disk_ranges", lambda: iter(()))
    runtime = DockerRuntime("ours", NoDisks())
    with pytest.raises(base.RuntimeUnavailable, match="no guest uid"):
        asyncio.run(runtime._free_uid())


def test_a_microvm_past_the_reservation_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(uid_claims, "CLAIMS", tmp_path / "uids")
    monkeypatch.setattr(uid_claims, "microvm_uids", lambda: iter(()))
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    with pytest.raises(base.RuntimeUnavailable, match="no guest uid"):
        runtime._claim_uid("m-a")
