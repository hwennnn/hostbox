import tomllib
from dataclasses import replace

import pytest
from install_fakes import tree
from test_host_wide import BUSY, PLAIN

from hostbox.cli.mac import flags
from hostbox.cli.parser import build
from hostbox.host import disk
from hostbox.host import install as host
from hostbox.host.changes import listed
from hostbox.host.checks import Verdict, report
from hostbox.host.install import Options
from hostbox.host.plan import Refused, size_pool

IMAGE = "var/lib/hostbox-pool.img"
ROOMY = replace(PLAIN, disk_free_gib=60)
NO_SWAP = replace(BUSY, swap_used_mib=0)


def row(facts, check):
    return next(f for f in report(facts).findings if f.check == check)


def image_gib(machine):
    return (machine.root / IMAGE).stat().st_size / 2**30


def test_the_pool_is_exactly_the_size_given(box, machine, release):
    host.install(box, release, ROOMY, Options(pool_gib=36))
    config = tomllib.loads((machine.root / "etc/hostbox/config.toml").read_text())
    assert image_gib(machine) == 36 and config["limits"]["disk_budget_gib"] == 32
    said = row(replace(ROOMY, pool_choice=36), "Disk limit").said
    assert "a disk pool of 36 GiB" in said and "32 GiB for all of them" in said


@pytest.mark.parametrize(
    ("facts", "gib", "words"),
    [(ROOMY, 7, "under one default machine's 5 GiB: give --pool-gib 8 to 50"),
     (ROOMY, 51, "leaves 9 of the 60 GiB free.*give --pool-gib 8 to 50"),
     (replace(ROOMY, dedicated=True), 54, "under the 7 GiB.*--pool-gib 8 to 53")],
    ids=["under one machine", "past the 10 GiB left free", "past the 7 GiB reserve"],
)  # fmt: skip
def test_a_size_that_does_not_fit_changes_nothing(
    box, machine, release, facts, gib, words
):
    with pytest.raises(Refused, match=words):
        host.install(box, release, facts, Options(pool_gib=gib))
    assert machine.changing() == [] and tree(machine.root) == {}


def test_dedicated_with_a_size_keeps_only_the_reserve_free(box, machine, release):
    host.install(box, release, ROOMY, Options(pool_gib=53, dedicated=True))
    assert image_gib(machine) == 53


def test_a_rerun_keeps_the_size_and_a_different_one_is_refused(box, machine, release):
    host.install(box, release, ROOMY, Options(pool_gib=36))
    before, machine.calls = tree(machine.root), []
    mounted = replace(ROOMY, quota_mount=True, data_mounted=True, data_empty=False)
    for options in (Options(pool_gib=36), Options()):
        host.install(box, release, mounted, options)
    with pytest.raises(Refused, match="hostbox's pool is 36 GiB.*uninstall --purge"):
        host.install(box, release, mounted, Options(pool_gib=20))
    assert machine.changing() == [] and tree(machine.root) == before


def test_the_list_shows_the_size_chosen_and_what_stays_free(box, machine, release):
    seen = []
    with pytest.raises(Refused, match="nothing is changed"):
        host.install(box, release, BUSY, Options(pool_gib=12), seen.extend)
    assert "Takes 12 GiB of the 60 GiB free" in "\n".join(seen)
    assert "48 GiB stays free for everything else" in "\n".join(seen)


def test_the_flag_reaches_the_installer_and_the_one_in_a_macs_vm():
    args = build().parse_args(["host", "install", "--from", "t", "--pool-gib", "12"])
    assert args.pool_gib == 12 and flags(args)[-2:] == ("--pool-gib", "12")


def test_swap_in_use_counts_as_memory_taken():
    with_swap = size_pool(16384, 15300, 8, 240, overhead_mib=0, swap_used=1024)
    assert with_swap == size_pool(16384, 14276, 8, 240, overhead_mib=0)
    assert report(BUSY).pool == report(replace(NO_SWAP, mem_available_mib=14276)).pool


def test_the_memory_row_names_swap_and_a_refusal_does_too():
    found = row(BUSY, "Memory")
    assert (found.verdict, found.said) == (Verdict.NOTE, (
        "15300 of 16384 MiB available, and 1024 of 4096 MiB of swap in use, "
        "which the plan counts as taken"
    ))  # fmt: skip
    small = replace(BUSY, mem_total_mib=4096, mem_available_mib=2400)
    assert row(small, "Memory").said == (
        "MemAvailable 2400 MiB minus 1024 MiB of swap in use and headroom 1024 MiB "
        "leaves a pool of 256 MiB, and one default machine reserves 519 MiB."
    )


def test_a_host_with_no_swap_in_use_is_unchanged():
    free = replace(NO_SWAP, swap_total_mib=0)
    assert report(NO_SWAP) == report(free)
    found = row(free, "Memory")
    assert (found.verdict, found.said) == (Verdict.OK, "15300 of 16384 MiB available")
    assert report(free).pool == size_pool(16384, 15300, 8, 60, overhead_mib=7)


def test_the_list_says_the_plan_counts_swap(box):
    pool = report(BUSY).pool
    said = "\n".join(listed(box, BUSY, pool, False, [], host.guests(BUSY)))
    assert "1024 of 4096 MiB of swap is in use, and the memory above counts it" in said
    assert "does not count" not in said


@pytest.mark.parametrize("image_mib", [768, 3 * 1024 + 768])
def test_freeing_what_the_stop_says_is_enough_beside_an_unfinished_pool(box, image_mib):
    # Review: a 768 MiB image added MiB to what was said but no GiB to the decision,
    # so freeing a little more than "0.2 GiB" still failed, then said "free 0 GiB".
    from hostbox.host.checks import _disk

    left = box.at(disk.FRESH)
    left.parent.mkdir(parents=True, exist_ok=True)
    with left.open("wb") as file:
        file.truncate(image_mib * 2**20)
    stops = 0
    for free in range(10 * 1024, 15 * 1024, 37):
        facts = replace(PLAIN, dedicated=True, pool_gib=0, data_mounted=False,
                        disk_free_gib=free // 1024, disk_free_mib=free)  # fmt: skip
        verdict, said = _disk(disk.pool_room(box, facts))
        if verdict.name != "STOP":
            continue
        stops += 1
        short = float(said.split("free ")[-1].split(" GiB")[0])
        assert short > 0, said
        more = free + int(short * 1024 + 0.5)
        facts = replace(facts, disk_free_gib=more // 1024, disk_free_mib=more)
        assert _disk(disk.pool_room(box, facts))[0].name != "STOP", (free, said)
    assert stops > 10


def test_the_list_counts_what_an_unfinished_pool_gives_back(box, machine, release):
    left = box.at(disk.FRESH)
    left.parent.mkdir(parents=True, exist_ok=True)
    with left.open("wb") as file:
        file.truncate(36 * 2**30)
    seen, busy = [], replace(BUSY, disk_free_gib=24, disk_free_mib=24 * 1024 + 9)
    assert disk.pool_room(box, busy).disk_free_mib == 60 * 1024 + 9
    with pytest.raises(Refused, match="nothing is changed"):
        host.install(box, release, busy, Options(pool_gib=36), seen.extend)
    assert "Takes 36 GiB of the 60 GiB free" in "\n".join(seen)
    assert "24 GiB stays free for everything else" in "\n".join(seen)


def test_a_mac_refuses_a_pool_too_small_before_it_makes_a_virtual_machine():
    args = build().parse_args(["host", "install", "--from", "t", "--pool-gib", "7"])
    with pytest.raises(Refused, match="under the 8 GiB one default machine needs"):
        flags(args)
