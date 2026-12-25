import json
import sys
from pathlib import Path
from statistics import median

from hostbox.bench.report import CEILINGS_MS, over_ceiling
from hostbox.bench.run import SCENARIO_NAMES, CannotMeasure, compared, measure
from hostbox.bench.table import rewrite
from hostbox.client.client import Client

CHOICES = (*SCENARIO_NAMES, "ceilings", "compare", "table")
CEILING_SAMPLES = 30
PERF = Path("docs/perf")
COMPARED = ("create-exec", "exec")
REGRESSION, INCONCLUSIVE = 1, 3


def said(run: dict) -> str:
    seen = f"bench: {run['scenario']} {run['status']}"
    if run["settings"].get("n"):
        seen += f" n={run['settings']['n']}"
        if run["rate_per_second"] is not None:
            seen += f" {run['rate_per_second']}/s"
    for name, key in (("", "percentiles"), ("raw ", "raw_percentiles")):
        if found := run[key]:
            seen += f", {name}p50 {found['p50']:.1f} ms, p95 {found['p95']:.1f} ms"
    if run["overhead_ms"] is not None:
        seen += f", overhead {run['overhead_ms']:.1f} ms"
    if run.get("image_bytes"):
        seen += f", image {run['image_bytes'] / 2**20:.0f} MiB"
    return f"{seen}, load {run['load_before'][0]:.1f}"


def overall(runs: list[dict], key: str) -> str | None:
    middles = [run[key]["p50"] for run in runs if run[key]]
    if not middles:
        return None
    return (
        f"bench: {key} p50 over {len(middles)} runs: median {median(middles):.1f} ms, "
        f"range {min(middles):.1f} to {max(middles):.1f}"
    )


def compare(args) -> int:
    if args.base is None:
        print("hostbox: compare needs --base, a checkout of the base", file=sys.stderr)
        return 2
    code = 0
    for scenario in COMPARED:
        kind = args.runtime or "docker"
        asked = args.base, kind, scenario, args.rounds, args.samples, args.template
        found = compared(*asked, args.config)
        print(f"bench: {scenario} {found['verdict']}: " + ", ".join(
            f"{key} {found[key]}" for key in ("ratio", "p", "base_median",
                                              "head_median") if key in found
        ))  # fmt: skip
        if args.out:
            with args.out.open("a") as file:
                file.write(json.dumps(found) + "\n")
        if found["verdict"] == "regression":
            code = REGRESSION
        elif found["verdict"] == "inconclusive" and not code:
            code = INCONCLUSIVE
    return code


def ceilings(client: Client, args) -> int:
    broken = 0
    for scenario in CEILINGS_MS:
        asked = scenario, 1, CEILING_SAMPLES, args.runtime, args.template
        for line in measure(client, *asked, args.config):
            print(said(line))
            if why := over_ceiling(line):
                print(f"bench: over a ceiling: {why}", file=sys.stderr)
                broken = 1
    return broken


def run(client: Client, args) -> int:
    if args.scenario == "ceilings":
        return ceilings(client, args)
    if args.scenario == "compare":
        return compare(args)
    if args.scenario == "table":
        rewrite(PERF)
        return 0
    runs = []
    try:
        asked = args.scenario, args.runs, args.samples, args.runtime, args.template
        for line in measure(client, *asked, args.config):
            runs.append(line)
            print(said(line))
            for note in line["notes"]:
                print(f"bench: {note}")
            if args.out:
                with args.out.open("a") as file:
                    file.write(json.dumps(line) + "\n")
    except CannotMeasure as why:
        print(f"hostbox: {why}", file=sys.stderr)
        return 1
    for key in ("percentiles", "raw_percentiles"):
        if text := overall(runs, key):
            print(text)
    return 0 if all(line["status"] == "ok" for line in runs) else 1
