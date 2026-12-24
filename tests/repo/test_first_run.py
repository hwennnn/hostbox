import json
import re

from cli_rig import FIRST_RUN
from journey import STEPS
from repo_docs import ROOT

from hostbox.host.install import connect_lines

CALL = re.compile(r"`(\w+)` with `(\{.*?\})`")
README = (ROOT / "README.md").read_text()


def readme_steps():
    block = re.search(r"<!-- first-run -->(.+?)<!-- /first-run -->", README, re.DOTALL)
    assert block, "README.md has no <!-- first-run --> block"
    # The journey calls its fresh machine demo. The guide uses its returned ID.
    calls = CALL.findall(block[1])
    assert all(json.loads(args)["machine"] == "ID" for _, args in calls[1:])
    assert json.loads(calls[-1][1])["confirm"] == "ID"
    return [(name, json.loads(args.replace('"ID"', '"demo"'))) for name, args in calls]


def test_the_readme_quick_start_is_the_journey():
    assert readme_steps() == list(STEPS)


def test_the_quick_start_holds_the_first_run():
    quick = README.split("## Quick start\n")[1].split("\n## ")[0]
    assert "<!-- first-run -->" in quick


def test_the_first_run_tables_are_what_the_acceptance_test_typed():
    hosts = (ROOT / "docs/spec/hosts.md").read_text()
    first = hosts.split("## The first run\n")[1].split("\n## ")[0]
    for argv in FIRST_RUN:
        assert f"`hostbox {' '.join(argv)}`" in first, argv
    assert "--host <" not in first
    printed = connect_lines(None, "user", "address", False, str) + "\n"
    printed += connect_lines(
        "https://box.tail1234.ts.net", "u", "a", True, lambda: "C0DE"
    )
    for line in printed.splitlines():
        if line.startswith("then"):
            assert line.split(": ", 1)[1] in first, line
            assert f"`{line}`" in hosts, line
    assert "<" not in printed
    quick = README.split("## Quick start\n")[1].split("\n## ")[0]
    for page in (quick, (ROOT / "SETUP.md").read_text()):
        before, pairing, _ = page.partition("hostbox connect local")
        assert "sg hostbox" not in page
        assert pairing and (
            "unset HOSTBOX_HOST HOSTBOX_URL HOSTBOX_TOKEN HOSTBOX_CONFIG_DIR "
            "HOSTBOX_DATA_DIR HOSTBOX_RUN_DIR HOSTBOX_PORT"
        ) in before
