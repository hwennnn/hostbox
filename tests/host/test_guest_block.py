import tomllib
from dataclasses import replace

import pytest
from install_fakes import FACTS, release_at

from hostbox.host import install as host
from hostbox.host.checks import Verdict, report
from hostbox.host.plan import Refused
from hostbox.host.uids import chosen
from hostbox.runtime.uid_claims import UidBlock, configured

VPS = "first:165536:65536\nsecond:231072:65536\n"
MOVED = UidBlock(1_000_000, 10_000_000)


def guests(facts):
    return next(f for f in report(facts).findings if f.check == "Guest uids")


def saved(machine):
    text = (machine.root / "etc/hostbox/config.toml").read_text()
    rows = [(machine.root / "etc" / name).read_text() for name in ("subuid", "subgid")]
    return text, configured(tomllib.loads(text)), rows


def test_the_chooser_takes_the_default_else_the_first_block_above_every_id():
    assert chosen("", "ubuntu:100000:65536\n", "")[0] == configured({})
    block, why = chosen("", VPS, VPS)
    assert block == MOVED and "200000 to 10199999" in why
    assert "first 165536 to 231071" in why and "second 231072" in why
    assert chosen("", "", "second:231072:65536\n")[0] == MOVED
    passwd = "svc:x:5000000:5000000::/:/bin/sh\n"
    assert chosen(passwd, "", "")[0] == UidBlock(6_000_000, 10_000_000)
    lima = "limauser:1074266112:1073741824\nhostbox:200000:10000000\n" + VPS
    assert chosen("", lima, lima)[0] == MOVED
    primary = "svc:x:1000:1001000::/:/bin/sh\n"
    assert chosen(primary, VPS, VPS)[0] == UidBlock(2_000_000, 10_000_000)
    assert chosen("grp:x:1001000:\n", VPS, VPS)[0] == UidBlock(2_000_000, 10_000_000)
    assert chosen("svc:x:2147483647:1000::/:/bin/sh\n", "", "")[0] == configured({})


def test_doctor_says_which_block_and_why_or_that_none_fits():
    full = guests(replace(FACTS, subuid="big:100000:4294000000\n"))
    assert full.verdict is Verdict.STOP and "fit under 2147483648" in full.said
    fresh = guests(replace(FACTS, subuid=VPS, subgid=VPS))
    assert fresh.verdict is Verdict.NOTE and "1000000 to 10999999" in fresh.said
    kept = guests(replace(FACTS, guest_uids=MOVED, subuid=VPS, subgid=VPS))
    assert kept.verdict is Verdict.NOTE and "config.toml records" in kept.said


def test_a_default_install_records_nothing_and_keeps_the_default(box, machine, release):
    host.install(box, release, FACTS)
    text, block, _ = saved(machine)
    assert "[guests]" not in text and block == configured({})
    with pytest.raises(Refused, match="Guest uids: 200000 to 10199999"):
        host.install(box, release, replace(FACTS, install_id="x", subuid=VPS))


def test_the_block_is_recorded_and_kept_by_a_rerun_an_upgrade_and_a_resize(
    box, machine, release, tmp_path
):
    host.install(box, release, replace(FACTS, subuid=VPS, subgid=VPS))
    first, machine.calls = saved(machine), []
    assert first[1:] == (MOVED, ["hostbox:1000000:10000000\n"] * 2)
    since = replace(FACTS, install_id="x", port_holder="hostboxd")
    host.install(box, release, since)
    assert saved(machine) == first
    newer = release_at(tmp_path / "newer", "0.2.0", "bbbbbbbbbbbb", b"new image")
    host.upgrade(box, newer, since)
    host.resize(box, since, lambda old, fresh: True)
    assert saved(machine)[1:] == first[1:]
    assert not [call for call in machine.calls if call[0] == "usermod"]

