import json
from argparse import Namespace
from dataclasses import replace

import pytest
from test_checks import READY, row

from hostbox.cli import doctor
from hostbox.host.changes import listed, others
from hostbox.host.checks import report
from hostbox.host.plan import pool_line, size_pool

NAMES = (
    *(f"x8k4g0wsk0ck4gc8gkw0ogk4-{142233445566 + n}" for n in range(26)),
    "service-runner", "gateway-redis", "gateway-realtime", "gateway-proxy",
    "gateway-db", "gateway",
)
USERS = (("postgres", 400), ("python3", 310), ("python3", 305),
         ("python3", 295), ("redis", 200))
BUSY = replace(READY, containers=NAMES, memory_users=USERS)
SUMMARY = (
    "32 running containers: gateway, gateway-db, gateway-proxy, gateway-realtime, "
    "gateway-redis and 27 more; largest: python3 x3 910 MiB, postgres 400 MiB, "
    "redis 200 MiB"
)


def test_busy_host_is_one_readable_row():
    assert row(BUSY, "Other workloads").said == SUMMARY
    line = next(s for s in doctor.text(report(BUSY)).splitlines()
                if "Other workloads" in s)
    assert len(line) < 200


def test_five_distinct_memory_users_leave_room_for_container_count():
    users = tuple((f"service-worker{n}", 300) for n in range(5))
    facts = replace(BUSY, memory_users=users)
    line = next(s for s in doctor.text(report(facts)).splitlines()
                if "Other workloads" in s)
    assert len(line) < 200
    assert "32 running containers" in line
    assert all(f"service-worker{n} 300 MiB" in line for n in range(5))


@pytest.mark.parametrize("generated", [
    "abcdef012345", "app-deadbeef1234", "app-abc123xyz789", "app_abc123xyz789",
    "bk0wks4co0sg8ckc8gg44w0k", "x8k4g0wsk0ck4gc8gkw0ogk4-web",
])
def test_generated_names_sort_after_chosen_names(generated):
    names = (generated, "zebra", "web", "database", "cache", "api")
    facts = replace(READY, containers=names)
    assert row(facts, "Other workloads").said == (
        "6 running containers: api, cache, database, web, zebra and 1 more"
    )


def test_short_hex_words_are_names_a_person_chose():
    names = ("db", "cafe", "add", "bk0wks4co0sg8ckc8gg44w0k", "web", "api", "redis")
    facts = replace(READY, containers=names)
    assert row(facts, "Other workloads").said == (
        "7 running containers: add, api, cafe, db, redis and 2 more"
    )


@pytest.mark.parametrize(("facts", "said"), [
    (READY, "none found"),
    (replace(READY, docker_denied=True), "containers: could not check"),
    (replace(READY, containers=("web",)), "1 running container: web"),
])
def test_empty_unreadable_and_single_container_text(facts, said):
    assert row(facts, "Other workloads").said == said


def test_install_reuses_doctors_summary_without_changing_other_work_detection(box):
    lines = listed(box, BUSY, report(BUSY).pool, False, [], BUSY.guest_uids)
    assert lines[0] == f"This host runs other work: {SUMMARY}."
    assert others(replace(READY, memory_users=USERS)) == []
    assert others(replace(READY, docker_denied=True)) == []


def test_json_keeps_every_container_and_each_unfolded_memory_user(monkeypatch, capsys):
    monkeypatch.setattr(doctor, "probe", lambda: BUSY)
    monkeypatch.setattr(doctor, "vm_disk_line", lambda: None)
    assert doctor.run(None, Namespace(isolation=False, json=True)) == 0
    found = json.loads(capsys.readouterr().out)
    said = next(f["said"] for f in found["findings"] if f["check"] == "Other workloads")
    assert said == (
        f"containers: {', '.join(NAMES)}; largest: "
        + ", ".join(f"{name} {mib} MiB" for name, mib in USERS)
    )


@pytest.mark.parametrize("dedicated", [False, True])
def test_pool_line_explains_the_cap_and_shared_host_cpus(dedicated):
    pool = size_pool(11914, 6016, 6, 42, overhead_mib=0)
    shared = " shared with the host" if not dedicated else ""
    assert pool_line(replace(pool, dedicated=dedicated)) == (
        "up to 7 machines at once, 3584 MiB of memory, "
        "a cap of "
        f"40 vCPUs on 5 CPUs{shared}, 18 GiB for all disks and snapshots"
    )
