import asyncio
import logging
from pathlib import Path

import pytest
from rig import Rig, bounded

from hostbox.domain.types import MachineState as S
from hostbox.domain.types import OperationType as T
from hostbox.engine.firewall import LIST, Firewall, nft
from hostbox.runtime.base import RuntimeUnavailable

FILE = Path("/etc/hostbox/firewall.nft")
TABLE = 'table inet hostbox {\n\tchain input {\n\t\tiifname "hostbox-*" drop\n\t}\n}\n'
GONE = "Error: No such file or directory"


class Nft:
    """The host's table inet hostbox as nft lists it, and what a load of FILE does."""

    def __init__(self):
        self.table, self.loads, self.refused = TABLE, 0, ""

    async def __call__(self, argv):
        if tuple(argv) == LIST:
            return (0, self.table, "") if self.table else (1, "", GONE)
        assert tuple(argv[-2:]) == ("-f", str(FILE))
        if self.refused:
            return 1, "", self.refused
        self.loads, self.table = self.loads + 1, TABLE
        return 0, "", ""


def started(nft):
    firewall = Firewall(FILE, run=nft)
    asyncio.run(firewall.check())
    return firewall


def check(firewall, times=1):
    for _ in range(times):
        asyncio.run(firewall.check())


@pytest.mark.parametrize(
    ("table", "what"),
    [(None, "missing"), (TABLE.replace(" drop", " accept"), "changed")],
)
def test_a_removed_or_changed_table_is_loaded_again_and_logged_once(
    caplog, table, what
):
    nft = Nft()
    firewall = started(nft)
    nft.table = table
    with caplog.at_level(logging.WARNING):
        check(firewall, 3)
    assert (nft.table, nft.loads, firewall.down) == (TABLE, 2, None)
    assert caplog.messages == [
        f"the firewall table inet hostbox was {what}: loaded {FILE} again"
    ]


def test_a_load_that_fails_is_reported_once_until_it_works(caplog):
    nft = Nft()
    firewall = started(nft)
    nft.table = None
    nft.refused = "Error: Could not process rule: Operation not permitted"
    with caplog.at_level(logging.WARNING):
        check(firewall, 3)
    assert firewall.down == (
        f"the firewall table inet hostbox is missing, and loading {FILE} failed: "
        "Error: Could not process rule: Operation not permitted"
    )
    assert caplog.messages == [firewall.down]
    nft.refused = ""
    check(firewall)
    assert (nft.table, firewall.down, len(caplog.messages)) == (TABLE, None, 2)


@bounded
async def test_no_guest_launches_while_the_table_is_down(tmp_path):
    rig = Rig(tmp_path / "db")
    rig.converger.unwalled = lambda: "the firewall table inet hostbox is missing"
    await rig.play(T.CREATE)
    assert (rig.machine().state, rig.operation().error_code) == (
        S.STOPPED, "start_failed",
    )  # fmt: skip
    assert await rig.runtime.list_instances() == []


@bounded
async def test_a_launch_waits_for_the_table_to_come_back(tmp_path):
    rig = Rig(tmp_path / "db")
    down = ["missing", "missing"]
    rig.converger.unwalled = lambda: down.pop() if down else None
    await rig.play(T.CREATE)
    assert rig.machine().state is S.RUNNING
    assert len(rig.clock.naps) >= 2


SAID = "f:1: Error: syntax error"


def test_a_table_emptied_right_after_a_load_is_never_the_one_wanted(caplog):
    host = Nft()
    firewall = started(host)
    real = host.__call__

    async def racing(argv):
        answer = await real(argv)
        if tuple(argv) != LIST:
            host.table = "table inet hostbox {\n}\n"
        return answer

    host.table = ""
    firewall._run = racing
    check(firewall)
    assert firewall.down and firewall.wanted == TABLE
    firewall._run = real
    check(firewall)
    assert firewall.down is None and host.table == TABLE


def test_nft_that_hangs_is_ended(tmp_path, monkeypatch):
    marker, slow = tmp_path / "late", tmp_path / "slow"
    slow.write_text(f"#!/bin/sh\nsleep 1\ntouch {marker}\n")
    slow.chmod(0o755)
    monkeypatch.setattr("hostbox.engine.firewall.NFT_SECONDS", 0.05)
    code, _, said = asyncio.run(nft((str(slow),)))
    assert code == 1 and "did not answer" in said
    import time

    time.sleep(1.2)
    assert not marker.exists()


def test_nft_says_the_first_line_of_its_error(tmp_path):
    shown = tmp_path / "nft"
    shown.write_text(f"#!/bin/sh\necho '{SAID}' >&2\necho '   ^' >&2\nexit 1\n")
    shown.chmod(0o755)
    assert asyncio.run(nft((str(shown), "-f", "x"))) == (1, "", SAID)



def test_the_route_out_is_mended_once_the_table_holds_and_degrades_until_it_is(caplog):
    host, refused, calls = Nft(), [], []

    async def mend():
        calls.append(1)
        if refused:
            raise RuntimeUnavailable(refused[0])

    firewall = Firewall(FILE, run=host, mend=mend)
    host.table, host.refused = None, "Error: Operation not permitted"
    check(firewall, 2)
    assert not calls and "table inet hostbox is missing" in firewall.down
    host.refused, refused[:] = "", ["the egress proxy's route out lost its rules"]
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        check(firewall, 3)
    back = f"the firewall table inet hostbox was missing: loaded {FILE} again"
    assert firewall.down == refused[0] and caplog.messages == [back, refused[0]]
    refused.clear()
    check(firewall)
    assert firewall.down is None and len(calls) == 4
