"""Summarize timing samples and check performance ceilings."""

from dataclasses import dataclass, field
from math import ceil
from statistics import median

CEILINGS_MS = {"create-exec": 2000, "exec": 500}


@dataclass(frozen=True)
class Sample:
    side: str
    ms: float | None
    phases: dict[str, float]
    error: str | None
    steps: dict[str, float] | None = field(default_factory=dict)
    image_bytes: int | None = None


def percentiles(values: list[float]) -> dict[str, float]:
    ordered = sorted(values)
    return {
        "p50": median(ordered), "p95": ordered[ceil(0.95 * len(ordered)) - 1],
        "min": ordered[0], "max": ordered[-1],
    }  # fmt: skip


def phase_medians(samples: list[Sample], key="phases") -> dict[str, dict[str, float]]:
    whole, parts = median(s.ms for s in samples), [getattr(s, key) for s in samples]
    names = dict.fromkeys(name for part in parts for name in part)
    middles = {n: median(p[n] for p in parts if n in p) for n in names}
    return {n: {"p50": m, "share": round(m / whole, 2)} for n, m in middles.items()}


def status_of(
    mine: list[Sample], raw: list[Sample], errors: int, floored: bool
) -> str:
    if errors:
        return "errors"
    if not mine and not raw:
        return "no_samples"
    if floored and mine and raw and min(s.ms for s in mine) < min(s.ms for s in raw):
        return "under_the_floor"
    return "ok"


def summarize(samples: list[Sample], floored: bool = True) -> dict[str, object]:
    errors = sum(s.error is not None for s in samples)
    mine = [s for s in samples if s.side == "hostbox"]
    raw = [s for s in samples if s.side == "raw"]
    status = status_of(mine, raw, errors, floored)
    summary = {
        "sample_count": len(samples), "error_count": errors, "status": status,
        "percentiles": None, "raw_percentiles": None, "overhead_ms": None, "phases": {},
        "steps": {},
    }  # fmt: skip
    if status != "ok":
        return summary
    if mine:
        summary["percentiles"] = percentiles([s.ms for s in mine])
        summary["phases"]["hostbox"] = phase_medians(mine)
        trusted = all(s.steps is not None for s in mine)
        summary["steps"] = phase_medians(mine, "steps") if trusted else None
        if sizes := [s.image_bytes for s in mine if s.image_bytes is not None]:
            summary["image_bytes"] = median(sizes)
    if raw:
        summary["raw_percentiles"] = percentiles([s.ms for s in raw])
        summary["phases"]["raw"] = phase_medians(raw)
    if mine and raw:
        ours, floor = summary["percentiles"], summary["raw_percentiles"]
        summary["overhead_ms"] = ours["p50"] - floor["p50"]
    return summary


def busy_note(before: list[float], after: list[float], cpus: int) -> str | None:
    if max(before[0], after[0]) < cpus:
        return None
    return (
        f"busy: load {before[0]} before and {after[0]} after on {cpus} CPUs. "
        "Every timing here includes time queued for a CPU."
    )


def over_ceiling(run: dict) -> str | None:
    if run["status"] != "ok":
        return f"{run['scenario']}: {run['status']}"
    limit, p95 = CEILINGS_MS[run["scenario"]], run["percentiles"]["p95"]
    if p95 > limit:
        return f"{run['scenario']}: p95 {p95:.0f} ms is over {limit} ms"
    return None
