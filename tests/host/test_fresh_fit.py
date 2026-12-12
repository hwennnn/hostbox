import socket
from dataclasses import replace

import pytest
from test_pool_fits import HINT, run
from test_probe import LINUX, facts, shell, write
from test_small_pool import FACTS
from test_upgrade import packed

from hostbox.cli import host as cli
from hostbox.cli.main import main
from hostbox.host import install as host
from hostbox.host.plan import Refused
from hostbox.host.probe import sampled

# 15100 MiB available less 3276 of headroom is 11824, a budget of 11776 with 48 MiB
# to spare, less than hostboxd holds once it runs.
SAMPLED = replace(FACTS, mem_available_mib=15100)
INSTALLED = replace(
    SAMPLED, install_id="i1", quota_mount=True, data_mounted=True, data_empty=False
)
HOSTBOXD_MIB = 87
STAT = "anon {}\nactive_file {}\ninactive_file {}\n"


@pytest.fixture
def fresh(box, machine, release):
    host.install(box, release, SAMPLED)
    return box


def after(taken: int, own: int = HOSTBOXD_MIB):
    return replace(INSTALLED, mem_available_mib=15100 - taken, own_mib=own)


@pytest.mark.parametrize(
    "now",
    [
        after(HOSTBOXD_MIB),  # hostboxd started
        after(HOSTBOXD_MIB + 25, HOSTBOXD_MIB + 25),  # and on Docker the proxy
        # and an engine the install added: one step, which counting hostboxd and
        # the proxy as the host's base keeps it within
        after(HOSTBOXD_MIB + 25 + 200, HOSTBOXD_MIB + 25),
    ],
)
def test_a_fresh_install_asks_for_no_resize(fresh, monkeypatch, capsys, now):
    for argv in (["doctor"], ["host", "status"]):
        code, out, _ = run(fresh, monkeypatch, capsys, now, 0, *argv)
        assert code == 0 and HINT not in out and "may still take" not in out


def test_a_host_short_by_more_than_a_step_is_told(fresh, monkeypatch, capsys):
    short = after(HOSTBOXD_MIB + 3072)
    _, out, _ = run(fresh, monkeypatch, capsys, short, 0, "host", "status")
    assert "Memory: 8704 MiB is left after the headroom, under the 11776 MiB" in out
    two = after(HOSTBOXD_MIB + 320)  # 11504 rounds down to 11264, two steps short
    _, out, _ = run(fresh, monkeypatch, capsys, two, 0, "host", "status")
    assert "Memory: 11264 MiB is left after the headroom, under the 11776" in out
    roomier = after(-2048)
    _, out, _ = run(fresh, monkeypatch, capsys, roomier, 0, "host", "status")
    assert f"{HINT} would give up to 26 machines at once" in out


@pytest.mark.parametrize("given,budget", [(None, 11776), ("15900000", 12032)])
def test_the_installer_sizes_from_what_install_sh_read_before_its_unpack(
    box, release, monkeypatch, given, budget
):
    seen = []

    def install(_box, _release, facts, *_):
        seen.append(facts)
        raise Refused("seen")

    monkeypatch.setattr(cli, "target", lambda: box)
    monkeypatch.setattr(cli, "probe", lambda: FACTS)
    monkeypatch.setattr(cli.host, "install", install)
    monkeypatch.delenv("HOSTBOX_MEMINFO", raising=False)
    if given:
        sample = f"MemTotal: 16777216 kB\nMemAvailable: {given} kB\nSwapTotal: 0 kB\n"
        monkeypatch.setenv("HOSTBOX_MEMINFO", sample)
    tarball, digest = packed(release)
    assert main(["host", "install", "--from", str(tarball), "--sha256", digest]) == 1
    assert host.report(seen[0]).pool.mem_budget_mib == budget


@pytest.fixture
def closed_port():
    with socket.create_server(("127.0.0.1", 0)) as held:
        return held.getsockname()[1]


def test_the_probe_reads_what_hostboxd_and_the_proxy_hold(tmp_path, closed_port):
    assert facts(tmp_path, closed_port).own_mib == 0  # nothing installed
    unit = "sys/fs/cgroup/system.slice/hostboxd.service"
    write(tmp_path, f"{unit}/memory.current", f"{100 << 20}\n")
    write(tmp_path, f"{unit}/memory.stat", STAT.format(80 << 20, 6 << 20, 7 << 20))
    assert facts(tmp_path, closed_port).own_mib == 87
    write(tmp_path, "etc/hostbox/install_id", "i1\n")
    write(tmp_path, "etc/hostbox/config.toml", 'runtime = "docker"\n')
    scope = "system.slice/docker-0123abcd.scope"
    write(tmp_path, "proc/4242/cgroup", f"0::/{scope}\n")
    write(tmp_path, f"sys/fs/cgroup/{scope}/memory.current", f"{30 << 20}\n")
    write(tmp_path, f"sys/fs/cgroup/{scope}/memory.stat", STAT.format(25, 5 << 20, 0))
    inspect = "docker inspect --format {{.State.Pid}} hostbox-egress-i1"
    found = facts(tmp_path, closed_port, shell(LINUX | {inspect: "4242\n"}))
    assert found.own_mib == 87 + 25
    stopped = facts(tmp_path, closed_port, shell(LINUX | {inspect: "0\n"}))
    assert stopped.own_mib == 87


GIVEN = "MemTotal: 16777216 kB\nMemAvailable: 15900000 kB\n"


@pytest.mark.parametrize(
    "facts,meminfo",
    [
        # Review: guests grew during the unpack, and their use now would be added
        # back to a reading from before it.
        (replace(FACTS, guests_mib=4096, mem_available_mib=3504), GIVEN),
        (replace(FACTS, guests_mib=None), GIVEN),
        (FACTS, "MemTotal: 33554432 kB\nMemAvailable: 33000000 kB\n"),
        (FACTS, "MemTotal: 16777216 kB\nMemAvailable: 20000000 kB\n"),
        (FACTS, "MemAvailable: 15900000 kB\n"),
    ],
)
def test_a_sample_that_cannot_be_trusted_is_not_taken(facts, meminfo):
    assert sampled(facts, meminfo) == facts


def test_a_sample_gives_its_available_memory_and_nothing_else():
    # Review: a SwapFree above SwapTotal made swap's use negative and grew the pool.
    swap = "SwapTotal: 0 kB\nSwapFree: 8388608 kB\n"
    assert sampled(FACTS, GIVEN + swap) == replace(FACTS, mem_available_mib=15527)
