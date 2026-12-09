"""What the boot-time probe counts as an answer: the resolver's, an open connection
out, and any reply from the proxy to the probe's disallowed CONNECT but a refusal. And
what counts as probing every 10 ms: each kind on its own ticks, through the window."""

import pytest

from tests.runtime.test_docker_boot_probe import answers, cadence

MS = 1_000_000
KINDS = ["dns example.com", "dns 1.0.201.10.in-addr.arpa",
         "dns 2.0.201.10.in-addr.arpa",
         "out 1.1.1.1:443", "proxy 10.201.0.2:3128"]  # fmt: skip


def run(*lines: str) -> tuple[int, str]:
    stamped = [f"{1000 + n} {line}\n" for n, line in enumerate(lines)]
    return 2000, "".join(stamped) + "done\n"


def test_only_a_refusal_or_no_reply_from_the_proxy_is_not_an_answer():
    said = ["proxy 10.201.0.2:3128 said=HTTP/1.1_200_Connection_established",
            "proxy 10.201.0.2:3128 said=\x16\x03"]  # fmt: skip
    assert answers([run(*said)]) == [f"{1000 + n} {x}" for n, x in enumerate(said)]
    quiet = ["proxy 10.201.0.2:3128 said=HTTP/1.1_403_Forbidden",
             "proxy 10.201.0.2:3128 said=", "proxy 10.201.0.2:3128 TimeoutError",
             "proxy 10.201.0.2:3128 ConnectionRefusedError",
             "dns example.com rcode=2_answers=0",
             "out 1.1.1.1:443 OSError"]  # fmt: skip
    assert answers([run(*quiet)]) == []


def probes(every: dict[str, list[int]]) -> str:
    lines = [(at + 20 * MS, f"{at + 20 * MS} {kind} TimeoutError {at}")
             for kind, starts in every.items() for at in starts]  # fmt: skip
    return "".join(line + "\n" for _, line in sorted(lines)) + "done\n"


def test_each_kind_probes_every_10_ms_from_before_the_helper_to_after_ready():
    ticks = {kind: [n * 10 * MS for n in range(300)] for kind in KINDS}
    assert cadence(500 * MS, probes(ticks), 300 * MS) == dict.fromkeys(KINDS, 10)


@pytest.mark.parametrize("why", ["in series", "late", "stopped", "gap"])
def test_a_probe_that_misses_its_ticks_is_refused(why):
    ticks = {kind: [n * 10 * MS for n in range(300)] for kind in KINDS}
    if why == "in series":  # five kinds one after another, each waiting 20 ms
        ticks = {k: [(n * 110 + i * 20) * MS for n in range(28)]
                 for i, k in enumerate(KINDS)}  # fmt: skip
    elif why == "late":  # started only after the helper ended
        ticks["out 1.1.1.1:443"] = [n * 10 * MS for n in range(31, 300)]
    elif why == "stopped":  # nothing after the launch said ready
        ticks["dns example.com"] = [n * 10 * MS for n in range(50)]
    else:
        ticks["dns example.com"] = [n * 10 * MS for n in range(300) if not 20 < n < 30]
    with pytest.raises(AssertionError):
        cadence(500 * MS, probes(ticks), 300 * MS)
