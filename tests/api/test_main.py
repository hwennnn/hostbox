import asyncio
import re
import subprocess
import sys
import tomllib
from unittest.mock import AsyncMock

import httpx
import pytest
from test_lifecycle_contract import finish, serving

from hostbox.daemon import (
    NOT_YET,
    CannotStart,
    allowing,
    host_from,
    runtime_kind,
    started_runtime,
)
from hostbox.engine.holders import HOLD_SECONDS, keep_held
from hostbox.host.units import REFUSED
from hostbox.runtime.base import RuntimeUnavailable
from hostbox.runtime.docker import DockerRuntime
from hostbox.store.store import Store

LAUNCH = """
import hostbox.daemon as daemon
from hostbox.cli.main import main
daemon.PORT = 0
main(["up", "--runtime", "fake"])
"""


def serve(home):
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin"}
    return subprocess.Popen(
        [sys.executable, "-c", LAUNCH], env=env, stderr=subprocess.PIPE, text=True
    )


def bound_url(process):
    for line in process.stderr:
        if found := re.search(r"running on (http://127\.0\.0\.1:\d+)", line):
            return found.group(1)
    raise AssertionError("hostboxd exited before it listened")


def test_up_serves_the_fake_runtime_on_loopback(tmp_path):
    process = serve(tmp_path)
    try:
        url = bound_url(process)
        served = {"Host": url.removeprefix("http://")}
        healthy = httpx.get(f"{url}/healthz", headers=served)
        assert healthy.json()["status"] in ("starting", "ok")
        token = (tmp_path / ".hostbox/token").read_text()
        assert re.fullmatch(r"hbo_[A-Za-z0-9_-]{43}", token)
        assert (tmp_path / ".hostbox/token").stat().st_mode & 0o777 == 0o600
        assert (tmp_path / ".hostbox/hostbox.sqlite3").exists()
        headers = served | {
            "Authorization": f"Bearer {token}", "Idempotency-Key": "k",
        }  # fmt: skip
        made = httpx.post(f"{url}/v1/machines", json={"name": "t"}, headers=headers)
        assert made.status_code == 202
        templates = httpx.get(f"{url}/v1/templates", headers=headers).json()
        assert templates["templates"][0]["id"] == "base"
    finally:
        process.terminate()
        process.wait(10)
    second = serve(tmp_path)
    try:
        bound_url(second)
        assert (tmp_path / ".hostbox/token").read_text() == token
    finally:
        second.terminate()
        second.wait(10)


def test_config_sets_the_pool_the_limits_and_the_hosts(tmp_path):
    assert host_from({}).budget.max_instances == 4
    config = tomllib.loads("""
[pool]
max_instances = 2
mem_budget_mib = 1024
vcpu_budget = 3
max_queue = 5
[limits]
max_machine_mem_mib = 512
max_machine_vcpus = 1
disk_budget_gib = 9
[server]
allowed_hosts = ["Box.tail.ts.net"]
""")
    host = host_from(config)
    assert (host.budget.max_instances, host.budget.mem_budget_mib) == (2, 1024)
    assert host.budget.vcpu_budget == 3
    assert (host.max_queue, host.max_machine_mem_mib) == (5, 512)
    assert (host.max_machine_vcpus, host.disk_budget_gib) == (1, 9)
    assert host.allowed_hosts == ("box.tail.ts.net",)


def test_the_flag_wins_then_the_config_then_docker():
    assert runtime_kind("fake", {"runtime": "docker"}) == "fake"
    assert runtime_kind(None, {"runtime": "fake"}) == "fake"
    assert runtime_kind(None, {}) == "docker"


def test_the_configs_cgroup_parent_reaches_docker(monkeypatch):
    monkeypatch.setattr(DockerRuntime, "version", AsyncMock(return_value="29.9.2"))
    config = {"cgroup_parent": "hostbox.slice"}
    runtime, facts = started_runtime("docker", config, "ours")
    assert runtime.cgroup_parent == "hostbox.slice"
    assert facts["runtime_version"] == "29.9.2"
    assert started_runtime("docker", {}, "ours")[0].cgroup_parent is None


def test_a_disk_pool_in_the_config_makes_docker_claim_its_limit(monkeypatch):
    monkeypatch.setattr(DockerRuntime, "version", AsyncMock(return_value="29.9.2"))
    config = {"disk_pool": "/var/lib/hostbox"}
    assert started_runtime("docker", config, "ours")[0].capabilities().disk_limit
    assert not started_runtime("docker", {}, "ours")[0].capabilities().disk_limit


def test_a_runtime_this_hostbox_lacks_is_named(tmp_path):
    (tmp_path / ".hostbox").mkdir()
    (tmp_path / ".hostbox/config.toml").write_text('runtime = "qemu"\n')
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    run = [sys.executable, "-m", "hostbox", "up"]
    done = subprocess.run(run, capture_output=True, text=True, env=env, timeout=30)
    assert done.returncode == REFUSED
    assert "no qemu runtime" in done.stderr


def test_up_says_when_it_cannot_reach_docker(tmp_path):
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    (tmp_path / "not-a-socket").touch()
    env["DOCKER_SOCKET"] = str(tmp_path / "not-a-socket")
    code = LAUNCH.replace("fake", "docker")
    done = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert "cannot reach Docker" in done.stderr


def test_docker_out_of_reach_is_not_a_refusal(monkeypatch):
    gone = AsyncMock(side_effect=RuntimeUnavailable("not running"))
    monkeypatch.setattr(DockerRuntime, "version", gone)
    with pytest.raises(CannotStart, match="cannot reach Docker") as caught:
        started_runtime("docker", {}, "ours")
    assert caught.value.code == NOT_YET


def test_firecracker_without_its_binaries_says_so(monkeypatch):
    monkeypatch.setattr(
        "hostbox.runtime.firecracker.shutil.which", lambda _, path=None: None
    )
    with pytest.raises(CannotStart, match="jailer and firecracker") as refused:
        started_runtime("firecracker", {}, "ours")
    assert refused.value.code == REFUSED


def test_a_docker_policy_reads_each_machines_hosts_from_the_store(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(DockerRuntime, "version", AsyncMock(return_value="29.9.2"))
    store = Store(tmp_path / "db")
    with serving(store) as client:
        made = [
            finish(client, client.post("/v1/machines", json={"egress": egress}))["id"]
            for egress in ({"mode": "allowlist"}, {"mode": "none"})
        ]
    allowed = allowing(store)
    assert started_runtime("docker", {}, "ours", allowed=allowed)[0].allowed is allowed
    assert allowed() == {made[0]: []}
    store.close()


def test_a_configured_loopback_name_on_another_port_stops_up(tmp_path):
    (tmp_path / ".hostbox").mkdir(mode=0o700)
    names = '[server]\nallowed_hosts = ["localhost:8817"]\n'
    (tmp_path / ".hostbox/config.toml").write_text(names)
    _, said = serve(tmp_path).communicate(timeout=30)
    assert "hostbox: [server] allowed_hosts entry 'localhost:8817'" in said
    assert "Traceback" not in said


def test_only_an_installed_hostboxd_holds_templates(monkeypatch):
    """A developer's hostboxd shares an engine whose templates are not its own."""
    monkeypatch.setattr(DockerRuntime, "version", AsyncMock(return_value="29.9.2"))
    assert started_runtime("docker", {}, "ours", installed=True)[0].holding("shop")
    assert started_runtime("docker", {}, "ours")[0].holding is None


def test_holding_runs_at_start_and_again_after_a_failure():
    passes = AsyncMock(side_effect=[RuntimeUnavailable("gone"), None])
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(keep_held(passes, sleep))
    assert passes.await_count == 2 and sleep.await_args.args == (HOLD_SECONDS,)
