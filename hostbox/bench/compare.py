"""Compare round medians with a rank-sum test."""

from collections import Counter
from dataclasses import dataclass
from math import comb
from statistics import median

RATIO = 1.15
ALPHA = 0.01


@dataclass(frozen=True)
class Side:
    rounds: list[list[float]]
    errors: int = 0

    def medians(self) -> list[float]:
        return [median(round) for round in self.rounds]


def doubled_ranks(values: list[float]) -> dict[float, int]:
    """Twice the mid-rank of each value, so that ties stay whole numbers."""
    ranks, below = {}, 0
    for value, count in sorted(Counter(values).items()):
        ranks[value] = 2 * below + count + 1
        below += count
    return ranks


def rank_sum_p(base: list[float], head: list[float]) -> float:
    """Exact chance that head's ranks sum this high if the two sides are the same."""
    ranks = doubled_ranks(base + head)
    sums = [Counter({0: 1})] + [Counter() for _ in head]
    for value in base + head:
        for taken in range(len(head) - 1, -1, -1):
            for total, ways in sums[taken].items():
                sums[taken + 1][total + ranks[value]] += ways
    seen = sum(ranks[value] for value in head)
    high = sum(ways for total, ways in sums[-1].items() if total >= seen)
    return high / comb(len(base) + len(head), len(head))


def compare(
    base: Side, head: Side, ratio: float = RATIO, alpha: float = ALPHA
) -> dict[str, object]:
    if base.errors or head.errors:
        errors = {"base_errors": base.errors, "head_errors": head.errors}
        return {"verdict": "inconclusive"} | errors
    ours, theirs = head.medians(), base.medians()
    found = median(ours) / median(theirs)
    p = rank_sum_p(theirs, ours)
    regressed = found > ratio and p < alpha
    return {
        "verdict": "regression" if regressed else "no_regression",
        "ratio": round(found, 3), "p": p, "limit": ratio, "alpha": alpha,
        "base_median": median(theirs), "head_median": median(ours),
        "rounds": len(ours),
    }  # fmt: skip
