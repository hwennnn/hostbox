import re

from repo_docs import ROOT

CELL = re.compile(r"(?<!\\)\|")


def cells(page, first):
    lines = (ROOT / page).read_text().splitlines()
    (line,) = [one for one in lines if one.startswith(f"| {first} |")]
    return [cell.strip() for cell in CELL.split(line)[1:-1]]


def seconds(cell):
    return int(re.match(r"(\d+) seconds", cell).group(1))


def job_bar():
    script = (ROOT / "scripts/install-job.sh").read_text()
    found = re.search(r"^INSTALL_BAR_MS=(\d+)$", script, re.MULTILINE)
    return int(found.group(1)) / 1000


def test_the_job_and_the_spec_hold_one_install_bar():
    claim = cells("docs/spec/hosts.md", "The install is quick")
    first_run = cells("docs/spec/hosts.md", "1 | The VPS, over SSH")
    target = cells("docs/spec/performance.md", "Install, script start to connect line")
    assert {
        "job": job_bar(),
        "claim": seconds(claim[3]),
        "first run": seconds(first_run[-1]),
        "target": seconds(target[1]),
        "ceiling": seconds(target[2]),
    } == dict.fromkeys(["job", "claim", "first run", "target", "ceiling"], 180)


def test_the_install_bar_clears_the_timings_it_rests_on():
    basis = cells("docs/spec/hosts.md", "The install is quick")[4]
    slowest = int(re.search(r"Measured: \d+ to (\d+) seconds", basis).group(1))
    assert slowest < job_bar()
