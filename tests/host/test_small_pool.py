import tomllib
from contextlib import closing
from dataclasses import replace
from functools import partial

import pytest
from install_fakes import release_at
from test_exec_contract import listening
from test_host_wide import BUSY
from test_self_test import run

from hostbox.api.app import create_app
from hostbox.api.host import Host
from hostbox.cli import doctor
from hostbox.cli import host as cli
from hostbox.cli.doctor import text
from hostbox.cli.main import main
from hostbox.client.client import Client, HostboxError
from hostbox.domain.capabilities import Capabilities
from hostbox.domain.types import Budget, Template
from hostbox.host import install as host
from hostbox.host.checks import report
from hostbox.host.install import Options
from hostbox.host.plan import Refused, pool_line, size_pool
from hostbox.runtime.fake import FakeRuntime
from hostbox.store.store import Store

FACTS = replace(BUSY, swap_used_mib=0)
PREFIX = (
    "up to 22 machines at once, 11776 MiB of memory, "
    "a cap of 56 vCPUs on 7 CPUs shared with the host, "
)


@pytest.mark.parametrize(
    "gib,budget,defaults,next_gib",
    [(8, 5, 1, 13), (10, 7, 1, 13), (13, 10, 2, 18), (20, 17, 3, 23)],
)
def test_plan_before_changes_and_doctor(
    box, machine, release, capsys, gib, budget, defaults, next_gib
):
    line = (
        f"{PREFIX}{budget} GiB for all disks and snapshots.\n"
        f"Disk budget holds "
        f"{defaults} default 5 GiB disk{'s' * (defaults != 1)}; "
        f"{defaults + 1} default machines need a pool of at least {next_gib} GiB"
    )

    assert len(f"Pool: {line.splitlines()[0]}") <= 160

    def decline(_):
        assert f"Pool: {line}." in capsys.readouterr().out
        assert machine.changing() == []
        return False

    with pytest.raises(Refused, match="nothing is changed"):
        host.install(box, release, FACTS, Options(pool_gib=gib), decline)
    recorded = replace(FACTS, pool_gib=gib, quota_mount=True)
    assert f"A pool sized now: {line}." in text(report(recorded))


@pytest.mark.parametrize("limited", [True, False])
def test_small_disks_and_self_test_share_a_small_pool(tmp_path, limited, capsys):
    pool = size_pool(16384, 15300, 8, 60, overhead_mib=0, room_gib=10)
    settings = Host(
        budget=Budget(
            max_instances=pool.max_instances,
            mem_budget_mib=pool.mem_budget_mib,
            vcpu_budget=pool.vcpu_budget,
        ),
        disk_budget_gib=7,
    )
    store = Store(tmp_path / "api.sqlite3")
    runtime = FakeRuntime(
        Capabilities(False, False, limited, False, 0),
        store.meta.install_id,
        templates=[Template(id="base", version="1", digest="sha256:b",
                            desktop=False, min_mem_mib=256)],
    )
    try:
        with listening(
            partial(create_app, store, runtime, settings, "hbo_t")
        ) as server:
            with closing(Client(server.url, "hbo_t")) as client:
                body = {"persistentDiskGiB": 1, "failFast": True}
                first = client.settle(client.create(body))
                assert first["state"] == "running"
                assert cli.self_test(client, existing=True)
                assert "Self-test passed:" in capsys.readouterr().out
                second = client.settle(client.create(body))
                assert second["state"] == "running"
                assert client.pool()["slots"]["held"] == 2
                if limited:
                    with pytest.raises(
                        HostboxError, match="disk budget is spent"
                    ) as err:
                        client.create(body | {"persistentDiskGiB": 6})
                    assert err.value.code == "quota_exceeded"
                else:
                    third = client.create(body | {"persistentDiskGiB": 6})
                    assert client.settle(third)["state"] == "running"
    finally:
        store.close()


def test_saved_cap_survives_rerun_and_upgrade_until_resize(
    box, machine, release, tmp_path, monkeypatch, capsys
):
    host.install(box, release, FACTS, Options(pool_gib=10))
    path = box.at(host.CONFIG)
    path.write_text(path.read_text().replace("max_instances = 22", "max_instances = 1"))
    saved = tomllib.loads(path.read_text())["pool"]
    assert saved["max_instances"] == 1
    mounted = replace(FACTS, quota_mount=True, data_mounted=True, data_empty=False)
    host.install(box, release, mounted)
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "probe", lambda: mounted)
    monkeypatch.setattr(cli, "as_root", lambda: None)
    monkeypatch.setattr(doctor, "target", lambda: box)
    monkeypatch.setattr(doctor, "probe", lambda: mounted)
    monkeypatch.setattr(cli, "version", lambda _: "0.2.0")
    monkeypatch.setattr(cli, "tested", lambda *args: None)
    hint = "sudo hostbox host resize would give up to 22 machines at once"
    for action in (
        lambda: main(["host", "status"]),
        lambda: main(["doctor"]),
        lambda: run(release_at(tmp_path / "newer", "0.2.0"), "upgrade"),
    ):
        capsys.readouterr()
        assert action() == 0
        output = capsys.readouterr().out
        assert hint in output and "saved cap of 1" in output
        assert "pool of at least" not in output
        assert tomllib.loads(path.read_text())["pool"] == saved
    assert main(["host", "resize", "--yes"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("Now: up to 1 machine at once,")
    assert lines[2].startswith(f"New: {PREFIX}7 GiB")
    assert "2 default machines need a pool of at least 13 GiB" in lines[3]
    assert tomllib.loads(path.read_text())["pool"]["max_instances"] == 22


@pytest.mark.parametrize(
    "total,available,cpus,gib,limit",
    [
        (2048, 1800, 2, 10, "memory"),
        (2048, 1800, 2, 13, "memory"),
        (2**20, 2**20, 64, 1000, "cap of 64"),
        (65536, 60000, 1, 100, "vCPUs"),
    ],
)
def test_bigger_pool_cannot_add_compute(total, available, cpus, gib, limit):
    facts = replace(
        FACTS,
        mem_total_mib=total,
        mem_available_mib=available,
        cpus=cpus,
        pool_gib=gib,
        quota_mount=True,
    )
    found = report(facts)
    said = text(found)
    assert "a bigger pool gives no more machines" in said and limit in said
    assert "pool of at least" not in said
    assert len(pool_line(found.pool)) <= 160


def test_unlimited_disks_count_measured_bytes(
    box, machine, release, monkeypatch, capsys
):
    facts = replace(FACTS, data_mounted=True, data_empty=False)
    host.install(box, release, facts)
    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "probe", lambda: facts)
    assert main(["host", "status"]) == 0
    for said in (capsys.readouterr().out, text(report(facts))):
        assert "budget counts what disks and snapshots really hold" in said
        assert "default 5 GiB disk" not in said and "pool of at least" not in said


def test_a_closed_config_keeps_the_doctor_report(box, machine, release):
    host.install(box, release, FACTS)
    folder = box.at("/etc/hostbox")
    folder.chmod(0)
    try:
        assert host.saved_pool_line(box, FACTS) == "not in the config"
    finally:
        folder.chmod(0o750)


def test_firecracker_disks_are_limited_without_a_disk_pool():
    assert host.disks_limited({"runtime": "firecracker"})
    assert host.disks_limited({"runtime": "docker", "disk_pool": True})
    assert not host.disks_limited({"runtime": "docker"})
