"""Every committed first-task run is in the README's table, as measured, and the host
rows of docs/spec/hosts.md name each system it ran on."""

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS = ROOT / "docs/perf/first-task"
COLUMNS = ("install", "connect", "mcp", "task", "total", "desktopBuild", "desktop",
           "desktopTotal")  # fmt: skip


def table_rows(readme: str, link: str) -> list[list[str]]:
    """The rows of the table that follows the paragraph that links to link."""
    section = readme.split(f"]({link})", 1)[1].split("\n\n", 2)[1]
    rows = section.splitlines()[2:]
    return [[c.strip() for c in r.strip("|").split("|")] for r in rows]


def cell(run: dict, column: str) -> str:
    if column in run:
        return f"{run[column]:.2f}"
    return "failed" if run.get("failed") == column else "-"


def test_every_run_is_in_the_readme_as_measured():
    readme, files = (RUNS / "README.md").read_text(), sorted(RUNS.glob("*/*.jsonl"))
    assert len(files) >= 5
    for path in files:
        link = path.relative_to(RUNS).as_posix()
        assert f"]({link})" in readme, f"README does not link {link}"
        runs = [json.loads(x) for x in path.read_text().splitlines()]
        rows = table_rows(readme, link)
        assert len(rows) == len(runs), link
        for row, run in zip(rows, runs, strict=True):
            # The first task done, then a desktop stage refused, is a result.
            assert run.get("failed") in (None, "desktopBuild", "desktop"), link
            assert "left" not in run and "total" in run, link
            assert row[1:] == [cell(run, c) for c in COLUMNS], link


def test_hosts_md_says_which_rows_ran():
    hosts = (ROOT / "docs/spec/hosts.md").read_text()
    section = hosts.split("### From a fresh host to the first agent task", 1)[1]
    section = section.split("\n## ", 1)[0]
    for path in RUNS.glob("lima-*"):
        row = re.fullmatch(r"lima-([a-z]+)-([\d.]+)(-firecracker)?", path.name)
        system, version, firecracker = row.groups()
        named = {"ubuntu": "Ubuntu", "debian": "Debian", "rocky": "Rocky Linux"}[system]
        said = f"{named} {version}" + " on Firecracker" * bool(firecracker)
        assert said in section, path.name
    assert "release 0.1.0" in section
    assert "2026-12-09" in section and "2026-12-12" in section
    assert "](../perf/first-task/README.md)" in section
    assert not re.search(r"commit [0-9a-f]{8}", section)
