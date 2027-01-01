"""The mean of an arm, and whether it beats another one. Once as it is, once with every doubt against it."""

from __future__ import annotations

import itertools
import math
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from syn_recipe.evals.pack import SCORED, Outcome

if TYPE_CHECKING:
    from collections.abc import Sequence

    from syn_recipe.evals.pack import Row

# Additions for one range. More would take minutes, for a table that somebody waits for.
_MOST_WORK = 50_000_000


@dataclass(frozen=True)
class Tries:
    """Of one arm. For each task a 1 for every run that solved it, and a 0 for every other."""

    by_task: dict[str, list[int]]


def tries(rows: Sequence[Row], arm: str, *, as_losses: bool) -> Tries:
    """All means and comparisons are made from these.

    ``as_losses`` also counts the runs that ended without a valid result. Such a run is repeated,
    because the harness can have failed by itself. But the agent can have made it fail too, and may
    not look better for that.
    """
    found: defaultdict[str, list[int]] = defaultdict(list)
    for row in rows:
        if row.arm == arm and (
            row.outcome in SCORED or (as_losses and row.ended_without_valid_result)
        ):
            found[row.task].append(int(row.outcome is Outcome.RESOLVED))
    return Tries(dict(found))


def views(rows: Sequence[Row], arm: str) -> list[Tries]:
    """Both ways to count, or only one if they are the same."""
    plain, strict = (tries(rows, arm, as_losses=counts) for counts in (False, True))
    return [plain] if plain == strict else [plain, strict]


def mean(values: Sequence[Fraction | int]) -> Fraction:
    """Exact. A range that ends at zero must not end a rounding error above it."""
    return sum((Fraction(v) for v in values), Fraction()) / len(values)


def rates(of: Tries, tasks: Sequence[str]) -> list[Fraction]:
    """Of each task by itself, so that one which was tried more often counts no more."""
    return [mean(of.by_task[task]) for task in tasks]


@dataclass(frozen=True)
class Interval:
    low: float
    high: float


def _unit(gaps: Sequence[Fraction]) -> int:
    return math.lcm(*(gap.denominator for gap in gaps))


def exact_interval(gaps: Sequence[Fraction]) -> Interval | None:
    """95% bootstrap interval from every way to draw as many tasks as there are.

    Trials of one task succeed or fail together, so drawing single runs would make three
    tries at one task look like three results. Counted, not sampled: a random sample can
    fall on either side of the limit by luck, and this decides who wins. None when every
    draw agrees: that is too little data for this method, not certainty.
    """
    unit = _unit(gaps)
    steps = [int(gap * unit) for gap in gaps]
    ways = {0: 1}
    for _ in steps:
        longer: Counter[int] = Counter()
        for total, count in ways.items():
            for step in steps:
                longer[total + step] += count
        ways = dict(longer)
    if len(ways) == 1:
        return None
    draws, seen, bounds = len(gaps) ** len(gaps), 0, list[Fraction]()
    for total in sorted(ways):
        before, seen = seen, seen + ways[total]
        for limit in (25, 975):
            if before * 1000 < limit * draws <= seen * 1000:
                bounds.append(Fraction(total, unit * len(gaps)))
    return Interval(*map(float, bounds))


def gaps(ours: Tries, theirs: Tries) -> list[Fraction]:
    """On the tasks that both have run."""
    shared = sorted(ours.by_task.keys() & theirs.by_task.keys())
    return [a - b for a, b in zip(rates(ours, shared), rates(theirs, shared), strict=True)]


def side(rate: float, interval: Interval | None) -> int:
    """1 if the first one is better, -1 if the second one is, and 0 if nobody can say."""
    # Without a range every task has the same gap.
    low, high = (interval.low, interval.high) if interval else (rate, rate)
    return (low > 0) - (high < 0)


def _side_of(found: Sequence[Fraction]) -> int:
    # The sums lie between minus and plus one for each task, and there is a round for each task.
    if 2 * _unit(found) * len(found) ** 3 > _MOST_WORK:
        return 0
    return side(float(mean(found)), exact_interval(found))


def holds(which: int, ours: Sequence[Tries], theirs: Sequence[Tries]) -> bool:
    """Whether the same one is better, whichever way the runs of either are counted.

    Also if the doubt is only about the better one: its failures can be its own, and those of the
    other one its harness's.
    """
    # The first pair is what everybody can see already.
    _, *others = itertools.product(ours, theirs)
    return all(_side_of(gaps(a, b)) == which for a, b in others)
