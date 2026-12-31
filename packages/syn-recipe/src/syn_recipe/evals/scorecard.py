"""Turn rows into a scorecard that does not claim more than they show."""

from __future__ import annotations

import itertools
import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness
from syn_recipe.evals.codex_arm import DIFFERENCES
from syn_recipe.evals.pack import SCORED, Outcome, Row

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from syn_recipe.evals.pack import Arm, Pack

# Below this, resampling can call a difference clear that two or three tasks made.
_ENOUGH_TASKS = 5


class BadRowsError(ValueError):
    """The rows cannot be compared, so no scorecard is made."""


@dataclass(frozen=True)
class Interval:
    low: float
    high: float


@dataclass(frozen=True)
class ArmScore:
    arm: str
    runs: int
    expected_runs: int
    resolved: int
    interval: Interval | None
    cost_usd: float | None
    # Weight of resolved tasks per dollar spent on all scored runs, failures included.
    value_per_usd: float | None
    median_wall_s: float | None
    median_build_wait_s: float | None
    # Sessions that say nothing about the arm and need another one. Many are a finding.
    reruns: int
    # What is known to have been paid for those, and how many have no price.
    rerun_cost_usd: float
    reruns_without_price: int
    # Submissions whose verdict is still missing. They need no new session.
    waiting: int
    # Solved, but the agent changed an existing test that the pack does not list.
    to_look_at: tuple[str, ...]

    @property
    def rate(self) -> float | None:
        return self.resolved / self.runs if self.runs else None

    @property
    def is_complete(self) -> bool:
        return self.runs == self.expected_runs


@dataclass(frozen=True)
class Difference:
    """``first`` minus ``second`` in resolved rate, on the tasks both have run.

    Every task counts the same, however often either arm has tried it.
    """

    first: str
    second: str
    tasks: int
    # Both arms have done every trial of the pack, not only of these tasks.
    is_complete: bool
    rate: float
    interval: Interval | None

    @property
    def verdict(self) -> str:
        if self.tasks < _ENOUGH_TASKS:
            return "too few tasks to say"
        if not self.is_complete:
            return "no conclusion before every run is done"
        # Without a range every task has the same gap.
        low, high = (self.interval.low, self.interval.high) if self.interval else (self.rate,) * 2
        return "a real gap on these tasks" if low > 0 or high < 0 else "no clear difference"


def _resolved(row: Row) -> int:
    return int(row.outcome is Outcome.RESOLVED)


def _mean(values: Sequence[Fraction | int]) -> Fraction:
    """Exact. A range that ends at zero must not end a rounding error above it."""
    return sum((Fraction(v) for v in values), Fraction()) / len(values)


def _exact_interval(gaps: Sequence[Fraction]) -> Interval | None:
    """95% bootstrap interval from every way to draw as many tasks as there are.

    Trials of one task succeed or fail together, so drawing single runs would make three
    tries at one task look like three results. Counted, not sampled: a random sample can
    fall on either side of the limit by luck, and this decides who wins. None when every
    draw agrees: that is too little data for this method, not certainty.
    """
    ways = {Fraction(): 1}
    for _ in gaps:
        longer: Counter[Fraction] = Counter()
        for total, count in ways.items():
            for gap in gaps:
                longer[total + gap] += count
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


def _by_task(rows: Sequence[Row]) -> dict[str, list[Row]]:
    grouped: dict[str, list[Row]] = defaultdict(list)
    for row in rows:
        grouped[row.task].append(row)
    return dict(grouped)


def _check(pack: Pack, rows: Sequence[Row]) -> None:
    trials = range(1, pack.protocol.trials_per_arm + 1)
    expected = {(a.id, t.id, n) for a in pack.arms for t in pack.tasks for n in trials}
    for row in rows:
        if row.pack_sha != pack.sha or (row.arm, row.task, row.trial) not in expected:
            msg = f"{row.arm}/{row.task}/{row.trial} is not from this {pack.name}"
            raise BadRowsError(msg)
    _check_sources(rows)
    scored = [r for r in rows if r.outcome in SCORED]
    # A submission that waits for its verdict is a second result to come.
    counts = Counter((r.arm, r.task, r.trial) for r in rows if r.outcome is not Outcome.INVALID)
    twice = [key for key, count in counts.items() if count > 1]
    if twice:
        msg = f"scored more than once, or scored and still waiting: {twice[0]}"
        raise BadRowsError(msg)
    _check_surroundings(scored)
    arms = {arm.id: arm for arm in pack.arms}
    for row in scored:
        if not _is_as_declared(arms[row.arm], row):
            msg = f"a run of {row.arm} did not use what the pack declares for it"
            raise BadRowsError(msg)


def _is_as_declared(arm: Arm, row: Row) -> bool:
    e = row.effective
    if (e.harness, e.model, e.effort) != (arm.harness, arm.model, arm.effort):
        return False
    seen = set(e.observed_models)
    # Antigravity never says which model ran, and a stopped run may not get to.
    may_be_silent = arm.harness is Harness.ANTIGRAVITY or row.outcome is Outcome.LIMIT
    return seen - set(arm.helper_models) == {arm.model} or (may_be_silent and not seen)


def _check_sources(rows: Sequence[Row]) -> None:
    """Also of invalid and waiting runs: their number and cost are shown."""
    if len({r.experiment for r in rows}) > 1:
        msg = "these runs are from more than one experiment"
        raise BadRowsError(msg)
    if len({r.attempt for r in rows}) < len(rows):
        msg = "one session is listed twice"
        raise BadRowsError(msg)
    jobs = [job for r in rows for job in (*r.quality.build_jobs, *r.quality.grading_jobs)]
    if len(set(jobs)) < len(jobs):
        msg = "one build counts for two runs"
        raise BadRowsError(msg)


def _check_surroundings(scored: Sequence[Row]) -> None:
    if len({r.effective.recipe_sha for r in scored}) > 1:
        msg = "the recipe changed between runs"
        raise BadRowsError(msg)
    if len({r.effective.environment_sha for r in scored}) > 1:
        msg = "the agents did not all have the same environment"
        raise BadRowsError(msg)
    # Also between arms: an upgrade must not look like a better model.
    for harness in {r.effective.harness for r in scored}:
        used = [r.effective for r in scored if r.effective.harness == harness]
        if len({(e.harness_version, e.harness_sha, e.hooks_enforced) for e in used}) > 1:
            msg = f"{harness} changed between runs"
            raise BadRowsError(msg)


def _median(values: Sequence[float]) -> float | None:
    return statistics.median(values) if values else None


def score_arms(pack: Pack, rows: Sequence[Row]) -> list[ArmScore]:
    _check(pack, rows)
    return [_score(pack, arm, [r for r in rows if r.arm == arm.id]) for arm in pack.arms]


def _score(pack: Pack, arm: Arm, mine: list[Row]) -> ArmScore:
    scored = [r for r in mine if r.outcome in SCORED]
    solved = _ended(mine, Outcome.RESOLVED)
    lost = _ended(mine, Outcome.INVALID)
    rates = [_mean([_resolved(r) for r in runs]) for runs in _by_task(scored).values()]
    expected = len(pack.tasks) * pack.protocol.trials_per_arm
    paid, unknown = _paid(scored)
    cost = None if unknown or not scored else paid
    solved_tasks = Counter(r.task for r in solved)
    value = sum(t.weight * solved_tasks[t.id] for t in pack.tasks)
    lost_paid, lost_unknown = _paid(lost)
    return ArmScore(
        arm=arm.id,
        runs=len(scored),
        expected_runs=expected,
        resolved=len(solved),
        interval=_exact_interval(rates) if len(scored) == expected else None,
        cost_usd=cost,
        value_per_usd=value / cost if cost else None,
        median_wall_s=_median([r.wall_s for r in scored]),
        median_build_wait_s=_median([r.build_wait_s for r in scored]),
        reruns=len(lost),
        rerun_cost_usd=lost_paid,
        reruns_without_price=lost_unknown,
        waiting=len(_ended(mine, Outcome.INFRA)),
        to_look_at=_to_look_at(solved),
    )


def _ended(rows: Sequence[Row], how: Outcome) -> list[Row]:
    return [r for r in rows if r.outcome is how]


def _to_look_at(solved: Sequence[Row]) -> tuple[str, ...]:
    return tuple(
        f"{r.task} #{r.trial}: {one_line(', '.join(r.changed_tests))}"
        for r in solved
        if r.changed_tests
    )


def _paid(rows: Sequence[Row]) -> tuple[float, int]:
    """What is known to have been paid, and how many have no price."""
    costs = [r.usage.cost_usd for r in rows]
    return sum(c for c in costs if c is not None), costs.count(None)


def compare(pack: Pack, rows: Sequence[Row], first: str, second: str) -> Difference | None:
    """Paired by task, so a hard task counts against both arms alike."""
    _check(pack, rows)
    a, b = (
        _by_task([r for r in rows if r.arm == arm and r.outcome in SCORED])
        for arm in (first, second)
    )
    shared = sorted(set(a) & set(b))
    if not shared:
        return None

    gaps = {
        t: _mean([_resolved(r) for r in a[t]]) - _mean([_resolved(r) for r in b[t]]) for t in shared
    }

    every = len(pack.tasks) * pack.protocol.trials_per_arm
    is_complete = all(sum(map(len, runs.values())) == every for runs in (a, b))
    return Difference(
        first,
        second,
        len(shared),
        is_complete,
        float(_mean(list(gaps.values()))),
        # Before that, tasks differ in their number of runs, and the exact count explodes.
        _exact_interval(list(gaps.values())) if is_complete else None,
    )


def one_line(text: str) -> str:
    """For what holds a name the agent chose: a line break in it could pass for a result."""
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _percent(share: float, sign: str = "") -> str:
    """Whole, unless that would turn something into nothing, or nearly all into all."""
    is_exact = share in (-1, 0, 1)
    shown = (f"{share:{sign}.{digits}%}" for digits in range(7))
    # The text itself, because it is not rounded the way round() does it.
    clear = (s for s in shown if is_exact or abs(float(s[:-1])) not in (0, 100))
    return next(clear, f"{share:{sign}.6%}")


def _range(interval: Interval | None, sign: str = "") -> str:
    if interval is None:
        return "too few to say"
    return f"{_percent(interval.low, sign)} to {_percent(interval.high, sign)}"


def _minutes(seconds: float | None) -> str:
    return "-" if seconds is None else f"{seconds / 60:.0f} min"


def _dollars(score: ArmScore) -> str:
    """The three cells about money."""
    if score.cost_usd is None:
        return "no price | no price | no price"
    each = f"${score.cost_usd / score.resolved:.2f}" if score.resolved else "no solves"
    value = "no price" if score.value_per_usd is None else f"{score.value_per_usd:.2f}"
    return f"{value} | {each} | ${score.cost_usd:.2f}"


def _line(s: ArmScore) -> str:
    share = "" if s.rate is None else f" ({_percent(s.rate)})"
    return (
        f"| {s.arm} | {s.resolved}/{s.runs}{share} "
        f"| {_range(s.interval)} | {_dollars(s)} | {_minutes(s.median_wall_s)} "
        f"| {_minutes(s.median_build_wait_s)} | {s.reruns} |"
    )


def _notes(s: ArmScore) -> Iterator[str]:
    if not s.is_complete:
        yield f"- **{s.arm} is incomplete**: {s.runs} of {s.expected_runs} runs."
    if s.waiting:
        yield f"- {s.arm} has {s.waiting} submissions waiting for a verdict."
    if s.reruns:
        unknown = s.reruns_without_price
        yield (
            f"- {s.arm} also cost {'at least ' if unknown else ''}${s.rerun_cost_usd:.2f} in "
            f"{s.reruns} invalid sessions{f', {unknown} without a price' if unknown else ''}."
        )
    for run in s.to_look_at:
        yield f"- Look at {s.arm} {run}. The agent changed this test."


def _differences(pack: Pack) -> Iterator[str]:
    """What an arm could not be given like the others, so that nobody takes them for equal."""
    if names := [arm.id for arm in pack.arms if arm.harness is Harness.CODEX]:
        yield f"- **{', '.join(names)} did not run in quite the same way**, because it is Codex:"
        yield from (f"  - {difference}." for difference in DIFFERENCES)


def _gap(pack: Pack, rows: Sequence[Row], first: str, second: str) -> str:
    d = compare(pack, rows, first, second)
    if d is None:
        return f"- {first} and {second} have no task in common."
    spread = "the same on every task" if d.is_complete else "no range yet"
    if d.interval:
        spread = _range(d.interval, "+")
    return (
        f"- {d.first} minus {d.second}: {_percent(d.rate, '+')} ({spread}) on "
        f"{d.tasks} shared tasks: {d.verdict}."
    )


def render(pack: Pack, rows: Sequence[Row]) -> str:
    scores = score_arms(pack, rows)
    lines = [
        f"# {pack.name}",
        "",
        "| Arm | Resolved | 95% range | Value per $ | Cost per solve | Cost | Median time | Median build wait | Invalid |",
        "|---|---|---|---|---|---|---|---|---|",
        *map(_line, scores),
        "",
        *itertools.chain.from_iterable(map(_notes, scores)),
        *_differences(pack),
        *(_gap(pack, rows, a.arm, b.arm) for a, b in itertools.combinations(scores, 2)),
        "",
        "Value per $ is the weight of the resolved tasks divided by the list price of all scored "
        "runs. Ranges come from resampling whole tasks; with few tasks they are too narrow.",
        "",
    ]
    return "\n".join(lines)
