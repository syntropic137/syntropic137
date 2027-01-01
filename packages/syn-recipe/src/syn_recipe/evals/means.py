"""How the runs of an arm are counted, and what that says about two arms.

Counted in two ways. As it is, a run without a valid result leaves no trace once its trial was
repeated, because a harness can fail by itself. But an agent can make it fail too, and would get
another chance. So the strict way makes such a trial a loss, whatever a later run did.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from syn_recipe.evals.pack import SCORED, Outcome

if TYPE_CHECKING:
    from collections.abc import Sequence

    from syn_recipe.evals.pack import Row


def counted(rows: Sequence[Row], *, strict: bool) -> list[tuple[Row, int]]:
    """Every scored run, each the only one of its trial, with 1 if it counts as solved."""
    spoiled = {r.slot for r in rows if strict and r.ended_without_valid_result}
    return [
        (r, int(r.outcome is Outcome.RESOLVED and r.slot not in spoiled))
        for r in rows
        if r.outcome in SCORED
    ]


def mean(values: Sequence[Fraction | int]) -> Fraction:
    """Exact. A range that ends at zero must not end a rounding error above it."""
    return sum((Fraction(v) for v in values), Fraction()) / len(values)


def rates(rows: Sequence[Row], tasks: Sequence[str], *, strict: bool) -> list[Fraction]:
    """Of each task by itself, so that one which was tried more often counts no more."""
    won = counted(rows, strict=strict)
    return [mean([solved for row, solved in won if row.task == task]) for task in tasks]


@dataclass(frozen=True)
class Interval:
    low: float
    high: float


def exact_interval(gaps: Sequence[Fraction]) -> Interval | None:
    """95% bootstrap interval from every way to draw as many tasks as there are.

    Trials of one task succeed or fail together, so drawing single runs would make three
    tries at one task look like three results. Counted, not sampled: a random sample can
    fall on either side of the limit by luck, and this decides who wins. None when every
    draw agrees: that is too little data for this method, not certainty.
    """
    ways, each = {Fraction(): 1}, Counter(gaps)
    for _ in gaps:
        longer: Counter[Fraction] = Counter()
        for total, count in ways.items():
            for gap, times in each.items():
                longer[total + gap] += count * times
        ways = dict(longer)
    if len(ways) == 1:
        return None
    draws, seen, bounds = len(gaps) ** len(gaps), 0, list[Fraction]()
    for total in sorted(ways):
        before, seen = seen, seen + ways[total]
        for limit in (25, 975):
            if before * 1000 < limit * draws <= seen * 1000:
                bounds.append(total / len(gaps))
    return Interval(*map(float, bounds))


def side(gaps: Sequence[Fraction], found: Interval | None) -> int:
    """1 if the first arm is better, -1 if the second one is, and 0 if nobody can say."""
    # Without a range every task has the same gap.
    low, high = (found.low, found.high) if found else (gaps[0], gaps[0])
    return (low > 0) - (high < 0)
