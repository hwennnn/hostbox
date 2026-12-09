import asyncio
import logging

import pytest

from hostbox.runtime import base
from hostbox.runtime import firecracker as fc
from hostbox.runtime import microvm_net as net
from hostbox.runtime.firecracker import FirecrackerRuntime

NAT = "table ip hostbox-egress-ours {\n\tchain postrouting {\n\t}\n}\n"
TABLE = "the table ip hostbox-egress-ours"
CHANGED, LINK = NAT.replace("\t}", "\t\tmasquerade\n\t}"), net.out_link("ours")


class Host:
    """The host's NAT table and forward rules as a flush leaves them."""

    def __init__(self):
        self.nat, self.rules, self.loads, self.refused = NAT, 2, 0, ""

    def run(self, argv, given=None):
        assert argv == ["nft", "-f", "-"] and given == net.nat("ours")
        if self.refused:
            raise base.RuntimeUnavailable(f"nft: {self.refused}")
        self.nat, self.loads = NAT, self.loads + 1

    def open_forward(self, install_id):
        missing, self.rules = 2 - self.rules, 2
        return missing


@pytest.fixture
def host(tmp_path, monkeypatch):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    host, folder = Host(), tmp_path / "netns"
    folder.mkdir()
    (folder / net.proxy_netns("ours")).touch()
    monkeypatch.setattr(fc, "NETNS", folder)
    monkeypatch.setattr(net, "owns", lambda install_id: True)
    monkeypatch.setattr(net, "listed_nat", lambda install_id: host.nat or None)
    monkeypatch.setattr(net, "run", host.run)
    monkeypatch.setattr(net, "open_forward", host.open_forward)
    return host, runtime, folder


def mend(runtime, times=1):
    for _ in range(times):
        asyncio.run(runtime.mend_route())


@pytest.mark.parametrize(
    ("before", "nat", "rules", "said"),
    [
        (0, "", 2, f"{TABLE} was missing: loaded it again"),
        (1, "", 2, f"{TABLE} was missing: loaded it again"),
        (1, CHANGED, 2, f"{TABLE} was changed: loaded it again"),
        (1, NAT, 0, f"the forward rules for {LINK} were missing: inserted them again"),
    ],
)
def test_what_a_flush_takes_is_put_back_and_logged_once(
    host, caplog, before, nat, rules, said
):
    host, runtime, _ = host
    mend(runtime, before)
    host.nat, host.rules, host.loads = nat, rules, 0
    with caplog.at_level(logging.WARNING):
        mend(runtime, 3)
    assert (host.nat, host.rules, host.loads) == (NAT, 2, int(nat != NAT))
    assert caplog.messages == [said]


def test_a_route_out_that_is_gone_is_never_put_back(host):
    host, runtime, folder = host
    (folder / net.proxy_netns("ours")).unlink()
    host.nat, host.rules = "", 0
    mend(runtime)
    assert (host.nat, host.rules, host.loads) == ("", 0, 0)


def test_a_load_that_fails_says_what_failed(host):
    host, runtime, _ = host
    host.nat, host.refused = "", "Error: Operation not permitted"
    with pytest.raises(base.RuntimeUnavailable) as said:
        mend(runtime)
    assert str(said.value) == (
        f"the egress proxy's route out {LINK} lost its rules in the host's firewall, "
        "and putting them back failed: nft: Error: Operation not permitted"
    )


@pytest.mark.parametrize("left", [CHANGED, ""])
def test_a_table_changed_or_gone_during_a_repair_is_not_adopted(
    host, monkeypatch, left
):
    host, runtime, _ = host
    mend(runtime)
    load, host.nat = host.run, ""

    def raced(argv, given=None):  # Another tool rewrites the table after the load.
        load(argv, given)
        host.nat = left

    monkeypatch.setattr(net, "run", raced)
    with pytest.raises(base.RuntimeUnavailable, match="did not load"):
        mend(runtime)
    monkeypatch.setattr(net, "run", load)
    mend(runtime)
    assert host.nat == NAT and runtime.nat_wanted == NAT


@pytest.mark.parametrize("fails", [False, True])
def test_a_graceful_stop_ends_the_screen_first_and_syncs_whatever_it_does(
    tmp_path, monkeypatch, fails
):
    runtime = FirecrackerRuntime("ours", tmp_path, "/usr/bin/true", "/usr/bin/true")
    ran = []

    async def inside(vm, argv, user, seconds):
        ran.append((argv[-1], user, seconds))
        if fails and argv[-1] == base.STOP_SCREEN:
            raise base.RuntimeUnavailable("the vsock dropped")

    monkeypatch.setattr(runtime, "_inside", inside)
    asyncio.run(runtime._flush(None, 10))
    kill = "kill -TERM -1"
    assert ran == [(base.STOP_SCREEN, "desktop", base.SCREEN_SECONDS),
                   (kill, "agent", 1), (kill, "desktop", 1), (fc.SETTLE, "init", 10),
                   ("sync", "init", fc.FLUSH_SECONDS)]  # fmt: skip
    ran.clear()
    asyncio.run(runtime._flush(None, 0))
    assert ran == [("sync", "init", fc.FLUSH_SECONDS)]
