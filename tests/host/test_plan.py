import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from hostbox.host.plan import (
    MIN_DISK_FREE_GIB,
    NESTED_LINE,
    Refused,
    VmCheck,
    pick_runtime,
    pool_image_gib,
    pool_line,
    saved_pool,
    size_pool,
)
from hostbox.host.plan import VirtualMachine as Vm
from hostbox.host.plan import isolation_statement as statement
from hostbox.runtime.disk_pool import DiskPool
from hostbox.runtime.docker import DockerRuntime

HOSTS = (Path(__file__).parents[2] / "docs/spec/hosts.md").read_text()


def fenced_after(lead):
    return re.search(rf"^{lead}\n\n```\n(.*?)\n```", HOSTS, re.M | re.S).group(1)


def number(cell):
    return int(re.search(r"[\d,]+", cell).group().replace(",", ""))


def worked_examples():
    table = re.search(r"(^\|.*\n)+", HOSTS.split("Two worked examples")[1], re.M)
    lines = table.group().splitlines()
    cells = [[c.strip(" `") for c in line.strip("|").split("|")] for line in lines]
    return [dict(zip(cells[0], row, strict=True)) for row in cells[2:]]


@given(st.integers(1, 2**24), st.floats(0, 1), st.integers(1, 512), st.integers(0, 64))
def test_pool_leaves_headroom(mem_total, fraction, cpus, overhead):
    mem_available = int(mem_total * fraction)
    headroom = max(1024, mem_total // 5)
    reservation = 512 + overhead
    try:
        pool = size_pool(mem_total, mem_available, cpus, 100, overhead_mib=overhead)
    except Refused:
        assert mem_available - headroom < reservation + 256
        return
    assert pool.headroom_mib == headroom
    assert pool.mem_budget_mib + pool.headroom_mib <= mem_available
    assert pool.slice_memory_max_mib <= mem_available
    assert 1 <= pool.max_instances <= 64
    assert pool.max_instances * reservation <= pool.mem_budget_mib


@given(st.integers(MIN_DISK_FREE_GIB, 2**20))
def test_the_slots_fit_the_disk_budget_at_the_default_disk(disk_free):
    pool = size_pool(2**20, 2**20, 64, disk_free, overhead_mib=0)
    room = min(disk_free // 2, disk_free - 10)
    budget = pool.disk_budget_gib
    assert pool_image_gib(budget) <= room < pool_image_gib(budget + 1)
    assert 1 <= pool.max_instances
    assert pool.max_instances * 5 <= pool.disk_budget_gib


def test_the_disk_budget_caps_the_slots_on_a_small_host():
    for disk_free, slots in ((18, 1), (25, 1), (26, 2), (40, 3), (46, 4)):
        pool = size_pool(16384, 15300, 8, disk_free, overhead_mib=0)
        assert pool.max_instances == slots


def test_firecracker_only_when_a_test_vm_booted():
    assert pick_runtime(None, True) == Vm()
    for kvm_failed, booted, failed in (
        (None, False, VmCheck.TEST_VM),
        (VmCheck.DEVICE, True, VmCheck.DEVICE),
        (VmCheck.API_VERSION, True, VmCheck.API_VERSION),
    ):
        assert pick_runtime(kvm_failed, booted).why_not == failed.value
        for flag in ({"require_vm": True}, {"override": "firecracker"}):
            with pytest.raises(Refused, match=re.escape(failed.value)):
                pick_runtime(kvm_failed, booted, **flag)
    assert "--runtime docker" in pick_runtime(None, True, override="docker").why_not
    with pytest.raises(Refused):
        pick_runtime(None, True, override="docker", require_vm=True)


def test_small_host_is_refused():
    with pytest.raises(Refused) as refusal:
        size_pool(2048, 1500, 2, 100, overhead_mib=0)
    assert all(figure in str(refusal.value) for figure in ("1500", "1024", "512"))
    with pytest.raises(Refused, match="9 GiB"):
        size_pool(16384, 15300, 8, 9, overhead_mib=0)
    assert size_pool(2048, 1536, 2, 100, overhead_mib=0).max_instances == 1
    with pytest.raises(Refused, match="517"):
        size_pool(2048, 1536, 2, 100, overhead_mib=5)


def test_docker_statement_names_the_shared_kernel_and_the_failed_check():
    fix = re.search(r"On EC2 it reads: `(.*?)`", HOSTS).group(1)
    wall = pick_runtime(VmCheck.DEVICE, False, virt="amazon")
    assert statement(wall, nested=True) == (
        fenced_after("On Docker:")
        .replace("<the check that failed>", VmCheck.DEVICE.value)
        .replace("<what to change>", fix)
    )
    assert pick_runtime(VmCheck.DEVICE, False).to_change != fix
    assert pick_runtime(None, False, virt="amazon").to_change == fix


@pytest.mark.parametrize("pool", [None, DiskPool(Path("/pool"))])
def test_the_statement_says_of_the_disk_what_the_runtime_enforces(pool):
    wall = pick_runtime(VmCheck.DEVICE, False)
    enforced = DockerRuntime("ours", AsyncMock(), pool=pool).capabilities().disk_limit
    assert enforced is (pool is not None)
    assert ("disk hold" in statement(wall, False, enforced)) is enforced


def test_vm_statement_adds_the_nested_line_only_when_nested():
    plain = fenced_after("On Firecracker:")
    line = re.search(r"one line is added: `(.*?)`", HOSTS).group(1)
    assert statement(Vm(), nested=False) == plain
    assert statement(Vm(), nested=True) == f"{plain}\n{line}"


def test_worked_examples_match_hosts_md():
    rows = worked_examples()
    assert len(rows) == 2
    for row in rows:
        total, available = number(row["MemTotal"]), number(row["MemAvailable"])
        cpus, disk_free = number(row["CPUs"]), number(row["Free disk"])
        pool = size_pool(total, available, cpus, disk_free, overhead_mib=0)
        assert pool.headroom_mib == number(row["Headroom"])
        assert pool.mem_budget_mib == number(row["mem_budget_mib"])
        assert pool.mem_budget_mib // 512 == number(row["Memory alone holds"])
        assert pool.vcpu_budget == number(row["vcpu_budget"])
        assert pool.disk_budget_gib // 5 == number(row["Disk alone holds"])
        assert pool.max_instances == number(row["max_instances"])


def test_a_saved_pool_keeps_the_cpus_of_the_slice():
    sized = size_pool(16384, 15300, 8, 45, overhead_mib=5)
    saved = {"mem_budget_mib": 2048, "max_instances": 4}
    limits = {"disk_budget_gib": 22, "max_machine_mem_mib": 2048}
    pool = saved_pool(saved | {"vcpu_budget": sized.vcpu_budget}, limits)
    assert pool.slice_cpus == sized.slice_cpus
    assert saved_pool(saved | {"vcpu_budget": 4}, limits).slice_cpus == 1


def test_the_rest_of_the_sizing_table():
    pool = size_pool(16384, 15300, 8, 220, overhead_mib=5)
    assert (pool.max_instances, pool.slice_memory_max_mib) == (20, 12953)
    assert (pool.slice_cpus, pool.disk_budget_gib) == (7, 104)
    assert size_pool(16384, 15300, 8, 45, overhead_mib=5).disk_budget_gib == 19
    assert pool.max_machine_mem_mib == 8192
    assert size_pool(16384, 15300, 8, 18, overhead_mib=0).disk_budget_gib == 5
    assert size_pool(2**20, 2**20, 64, 1000, overhead_mib=0).max_instances == 64
    one_cpu = size_pool(65536, 60000, 1, 100, overhead_mib=0)
    assert (one_cpu.vcpu_budget, one_cpu.max_instances) == (8, 8)
    assert one_cpu.slice_cpus == 1
    undone = size_pool(16384, 15300, 8, 100, overhead_mib=0, cpu_share=1)
    assert (undone.vcpu_budget, undone.max_instances) == (7, 7)


def test_the_pool_line_says_what_each_number_counts():
    said = pool_line(size_pool(3904, 3383, 4, 46, overhead_mib=0))
    assert "4 machines at once" in said
    assert "24 vCPUs shared on 3 CPUs" in said
    assert "20 GiB for all disks and snapshots" in said


def apple_words():
    found = re.search(
        r"`<the check that failed>` reads `(.*?)` and `<what to change>` reads `(.*?)`"
        r".*?gains the line `(.*?)`",
        HOSTS.split("### The isolation statement")[1], re.S,
    )  # fmt: skip
    return found.groups()


def test_a_guest_of_apples_hypervisor_picks_docker_even_where_kvm_works():
    why_not, to_change, _ = apple_words()
    wall = pick_runtime(None, True, apple_vm=True)
    assert (wall.why_not, wall.to_change) == (why_not, to_change)
    assert pick_runtime(None, True, override="firecracker", apple_vm=True) == Vm()
    with pytest.raises(Refused, match=re.escape(why_not)):
        pick_runtime(None, True, require_vm=True, apple_vm=True)
    failed = pick_runtime(VmCheck.DEVICE, False, apple_vm=True)
    assert failed.why_not == VmCheck.DEVICE.value


def test_firecracker_there_says_it_stops_at_the_60th_microvm():
    plain, nested = fenced_after("On Firecracker:"), NESTED_LINE
    line = apple_words()[2]
    assert line.startswith("This host stops every machine at its 60th microVM start")
    assert statement(Vm(), nested=True, apple_vm=True) == f"{plain}\n{nested}\n{line}"
    assert line not in statement(Vm(), nested=True)
