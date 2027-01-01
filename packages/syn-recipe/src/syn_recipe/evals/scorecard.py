"""Turn rows into a scorecard that does not claim more than they show."""

from __future__ import annotations

import itertools
import math
import statistics
from collections import Counter
from dataclasses import dataclass
from typing import TYPE_CHECKING

from syn_recipe.evals.differences import differences
from syn_recipe.evals.means import Interval, counted, exact_interval, mean, rates, side
from syn_recipe.evals.pack import SCORED, Outcome, Row

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from fractions import Fraction

    from syn_recipe.evals.pack import Arm, Pack

# Below this, resampling can call a difference clear that two or three tasks made.
_ENOUGH_TASKS = 5


# A number as the runs are counted, and the same the strict way, see `means`. None if nobody knows.
type _Both = tuple[float | None, float | None]


class BadRowsError(ValueError):
    """The rows cannot be compared, so no scorecard is made."""


@dataclass(frozen=True)
class Further:
    """What an arm did on tasks that another arm lacks. It is no part of a comparison."""

    tasks: tuple[str, ...]
    runs: int
    resolved: int
    cost_usd: float | None


@dataclass(frozen=True)
class ArmScore:
    """On the tasks that every arm with a scored run has run, unless a field says otherwise."""

    arm: str
    runs: int
    resolved: int
    # The mean of the tasks' own rates, so a task that was tried more often counts no more.
    rate: float | None
    # The same if a trial with a run that ended without a valid result is a loss.
    strict_rate: float | None
    # The runs of each task, if they are not all as many.
    uneven: str
    # On all tasks of the pack.
    all_runs: int
    expected_runs: int
    further: Further | None
    interval: Interval | None
    cost_usd: float | None
    # Weight of resolved tasks per dollar, failures included. The strict one also counts what the
    # invalid sessions cost, so it is never better. Infinite if solves cost nothing, and for the
    # second if nothing was solved.
    value_per_usd: _Both
    usd_per_solve: _Both
    median_wall_s: float | None
    median_build_wait_s: float | None
    # From here on it is about all tasks, or something would be missing unseen.
    # Sessions that say nothing about the arm. Many are a finding.
    reruns: int
    # Why it is not compared, or empty.
    kept_out: str
    # What is known to have been paid for reruns, and how many have no price.
    rerun_cost_usd: float
    reruns_without_price: int
    # Submissions whose verdict is still missing. They need no new session.
    waiting: int
    # Solved, but the agent changed an existing test that the pack does not list.
    to_look_at: tuple[str, ...]

    @property
    def is_complete(self) -> bool:
        return self.all_runs == self.expected_runs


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
    # 1 if the first is better, -1 if the second is. 0 unless there are enough tasks, every run is
    # done, and it is so too if either arm, or both, are counted the strict way.
    better: int
    # If only the strict way takes that away: how many runs ended without a valid result.
    doubtful: int

    @property
    def verdict(self) -> str:
        if self.tasks < _ENOUGH_TASKS:
            return "too few tasks to say"
        if not self.is_complete:
            return "no conclusion before every run is done"
        if self.doubtful:
            return f"not certain: {self.doubtful} runs ended without a valid result"
        return "a real gap on these tasks" if self.better else "no clear difference"


def _check(pack: Pack, rows: Sequence[Row]) -> None:
    trials = range(1, pack.protocol.trials_per_arm + 1)
    expected = {(a.id, t.id, n) for a in pack.arms for t in pack.tasks for n in trials}
    for row in rows:
        if row.pack_sha != pack.sha or (row.arm, row.task, row.trial) not in expected:
            msg = f"{row.arm}/{row.task}/{row.trial} is not from this {pack.name}"
            raise BadRowsError(msg)
    _check_sources(rows)
    _check_trials(rows)
    scored = _scored(rows)
    _check_surroundings(scored)
    arms = {arm.id: arm for arm in pack.arms}
    for row in scored:
        if not row.may_be_scored:
            msg = f"a run of {row.arm} counts as {row.outcome}, but was {row.objection}"
            raise BadRowsError(msg)
        if not _is_as_declared(arms[row.arm], row):
            msg = f"a run of {row.arm} did not use what the pack declares for it"
            raise BadRowsError(msg)


def _check_trials(rows: Sequence[Row]) -> None:
    # A submission that waits for its verdict is a second result to come.
    used = [r for r in rows if r.is_final or r.outcome is Outcome.INFRA]
    counts = Counter(r.slot for r in used)
    twice = [key for key, count in counts.items() if count > 1]
    if twice:
        msg = f"scored more than once, or scored and still waiting: {twice[0]}"
        raise BadRowsError(msg)


def _is_as_declared(arm: Arm, row: Row) -> bool:
    e = row.effective
    if (e.harness, e.model, e.effort) != (arm.harness, arm.model, arm.effort):
        return False
    seen = set(e.observed_models)
    # `Row.objection` says which row may name none.
    return not seen or seen - set(arm.helper_models) == {arm.model}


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
    why, shared = kept_out(rows), _shared(pack, rows, _compared(pack, rows))
    mine = {arm.id: [r for r in rows if r.arm == arm.id] for arm in pack.arms}
    return [_score(pack, arm, mine[arm.id], shared, why.get(arm.id, "")) for arm in pack.arms]


def _compared(pack: Pack, rows: Sequence[Row]) -> list[str]:
    ran = {r.arm for r in rows if r.outcome in SCORED} - kept_out(rows).keys()
    return [arm.id for arm in pack.arms if arm.id in ran]


def _shared(pack: Pack, rows: Sequence[Row], arms: Sequence[str]) -> tuple[str, ...]:
    """The tasks that each of these arms has run."""
    ran = {(r.arm, r.task) for r in rows if r.outcome in SCORED}
    return tuple(t.id for t in pack.tasks if arms and all((arm, t.id) in ran for arm in arms))


def kept_out(rows: Sequence[Row]) -> dict[str, str]:
    """Why an arm gets no place: a trial of it was begun and has no valid result.

    Without those trials the others look better than the arm is, so nothing may be concluded.
    """
    lost = {r.slot for r in rows if r.lost_its_login}
    begun = {r.slot for r in rows} - {r.slot for r in rows if r.outcome in SCORED} - lost
    why: dict[str, list[str]] = {}
    for slots, what in (
        (lost, "runs lost their login"),
        (begun, "trials have no valid result yet"),
    ):
        for arm, times in Counter(arm for arm, _, _ in slots).items():
            why.setdefault(arm, []).append(f"{times} {what}")
    return {arm: f"incomplete: {', '.join(parts)}" for arm, parts in why.items()}


def _further(every: Sequence[Row], shared: Sequence[str]) -> Further | None:
    scored = [r for r in every if r.task not in shared]
    if not scored:
        return None
    paid, unknown = _paid(scored)
    tasks = tuple(sorted({r.task for r in scored}))
    solved = _ended(scored, Outcome.RESOLVED)
    return Further(tasks, len(scored), len(solved), None if unknown else paid)


def _rate(rates: Sequence[Fraction]) -> float | None:
    return float(mean(rates)) if rates else None


def _rate_range(rates: Sequence[Fraction], *, is_complete: bool) -> Interval | None:
    """Before that, tasks differ in their number of runs, and the exact count explodes."""
    return exact_interval(rates) if rates and is_complete else None


def _uneven(scored: Sequence[Row]) -> str:
    times = Counter(r.task for r in scored)
    is_even = len(set(times.values())) < 2
    return "" if is_even else ", ".join(f"{task} {n}" for task, n in sorted(times.items()))


def _weight(pack: Pack, solved: Sequence[Row]) -> int:
    times = Counter(r.task for r in solved)
    return sum(t.weight * times[t.id] for t in pack.tasks)


def _money(pack: Pack, runs: Sequence[Row], *, strict: bool) -> _Both:
    """The value per dollar and the cost per solve."""
    used = [r for r in runs if strict or r.outcome in SCORED]
    paid, unknown = _paid(used)
    if unknown or not used:
        return None, None
    solved = [row for row, won in counted(runs, strict=strict) if won]
    if not solved:
        return 0.0, math.inf
    # A price of zero is a price.
    return _weight(pack, solved) / paid if paid else math.inf, paid / len(solved)


def _score(
    pack: Pack, arm: Arm, mine: list[Row], shared: tuple[str, ...], kept_out: str
) -> ArmScore:
    every = _scored(mine)
    inside = [] if kept_out else mine
    runs = [r for r in inside if r.task in shared]
    scored = _scored(runs)
    found, strictly = (rates(runs, shared if runs else (), strict=s) for s in (False, True))
    money, strict_money = (_money(pack, runs, strict=s) for s in (False, True))
    expected = len(pack.tasks) * pack.protocol.trials_per_arm
    paid, unknown = _paid(scored)
    lost = _ended(mine, Outcome.INVALID)
    lost_paid, lost_unknown = _paid(lost)
    return ArmScore(
        arm=arm.id,
        runs=len(scored),
        resolved=len(_ended(scored, Outcome.RESOLVED)),
        rate=_rate(found),
        strict_rate=_rate(strictly),
        uneven=_uneven(scored),
        all_runs=len(every),
        expected_runs=expected,
        further=_further(_scored(inside), shared),
        interval=_rate_range(found, is_complete=len(every) == expected),
        cost_usd=None if unknown or not scored else paid,
        value_per_usd=(money[0], strict_money[0]),
        usd_per_solve=(money[1], strict_money[1]),
        median_wall_s=_median([r.wall_s for r in scored]),
        median_build_wait_s=_median([r.build_wait_s for r in scored]),
        reruns=len(lost),
        kept_out=kept_out,
        rerun_cost_usd=lost_paid,
        reruns_without_price=lost_unknown,
        waiting=len(_ended(mine, Outcome.INFRA)),
        to_look_at=_to_look_at(_ended(every, Outcome.RESOLVED)),
    )


def _scored(rows: Sequence[Row]) -> list[Row]:
    return [r for r in rows if r.outcome in SCORED]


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


def _gaps(
    ours: Sequence[Row], theirs: Sequence[Row], tasks: Sequence[str]
) -> list[tuple[Fraction, ...]]:
    """For each task, the plain way first.

    All four ways, because the failures of one arm can be its own, and those of the other not.
    """
    return [
        tuple(a - b for a, b in zip(mine, other, strict=True))
        for mine in (rates(ours, tasks, strict=s) for s in (False, True))
        for other in (rates(theirs, tasks, strict=s) for s in (False, True))
    ]


def _winner(
    ranges: dict[tuple[Fraction, ...], Interval | None], *, is_enough: bool
) -> tuple[int, bool]:
    """Who is better in every way of counting, and if there is one only in the plain way."""
    sides = [side(gaps, found) for gaps, found in ranges.items()] or [0]
    is_same = len(set(sides)) == 1
    return sides[0] if is_enough and is_same else 0, bool(sides[0]) and not is_same


def compare(pack: Pack, rows: Sequence[Row], first: str, second: str) -> Difference | None:
    """Paired by task, so a hard task counts against both arms alike.

    None without a task in common, or if either arm gets no place.
    """
    _check(pack, rows)
    tasks = _shared(pack, rows, (first, second))
    if not tasks or {first, second} & kept_out(rows).keys():
        return None
    ours, theirs = ([r for r in rows if r.arm == arm] for arm in (first, second))
    ways = _gaps(ours, theirs, tasks)
    every = len(pack.tasks) * pack.protocol.trials_per_arm
    is_complete = {len(_scored(ours)), len(_scored(theirs))} == {every}
    # Before that, tasks differ in their number of runs, and the exact count explodes.
    ranges = {gaps: exact_interval(gaps) for gaps in dict.fromkeys(ways)} if is_complete else {}
    better, is_doubtful = _winner(ranges, is_enough=len(tasks) >= _ENOUGH_TASKS)
    doubtful = sum(r.ended_without_valid_result for r in (*ours, *theirs))
    return Difference(
        first,
        second,
        len(tasks),
        is_complete,
        float(mean(ways[0])),
        ranges.get(ways[0]),
        better,
        doubtful if is_doubtful else 0,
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


def _span(both: _Both, shown: Callable[[float], str]) -> str:
    """Both ends, or one number if they are the same."""
    if both[0] is None:
        return "no price"
    return " to ".join(dict.fromkeys("unknown" if x is None else shown(x) for x in both))


def _dollars(s: ArmScore) -> str:
    """The three cells about money."""
    value = _span(s.value_per_usd, lambda x: "no cost" if math.isinf(x) else f"{x:.2f}")
    each = _span(s.usd_per_solve, lambda x: "no solves" if math.isinf(x) else f"${x:.2f}")
    return f"{value} | {each} | {'no price' if s.cost_usd is None else f'${s.cost_usd:.2f}'}"


def _line(s: ArmScore) -> str:
    share, strict = ("-" if r is None else _percent(r) for r in (s.rate, s.strict_rate))
    return (
        f"| {s.arm} | {share} | {strict} | {s.resolved} of {s.runs} "
        f"| {_range(s.interval)} | {_dollars(s)} | {_minutes(s.median_wall_s)} "
        f"| {_minutes(s.median_build_wait_s)} | {s.reruns} |"
    )


def _notes(s: ArmScore) -> Iterator[str]:
    if not s.is_complete:
        yield f"- **{s.arm} is incomplete**: {s.all_runs} of {s.expected_runs} runs."
    if s.uneven:
        yield (
            f"- {s.arm} did not run each task equally often ({s.uneven}). Every task counts the "
            "same in its rate, but every run does in what is said about money and time."
        )
    if s.further:
        f = s.further
        cost = "no price" if f.cost_usd is None else f"${f.cost_usd:.2f}"
        yield (
            f"- Not in the table: {s.arm} also ran {', '.join(f.tasks)}, which another arm lacks. "
            f"{f.resolved} of {f.runs} runs resolved, {cost}."
        )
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


def _coverage(pack: Pack, rows: Sequence[Row], scores: Sequence[ArmScore]) -> Iterator[str]:
    """Which tasks the table is about, and which arm lacks each of the others."""
    inside = _compared(pack, rows)
    shared = _shared(pack, rows, inside)
    if not inside:
        yield "**There is no table**: no arm has a scored run that may be compared."
    elif not shared:
        yield "**Nothing to compare, so there is no table**: no task was run by every arm."
    else:
        yield (
            f"The table is about {len(shared)} of {len(pack.tasks)} tasks: those that every arm in "
            "it has run."
        )
    yield ""
    scored = {(r.arm, r.task) for r in rows if r.outcome in SCORED}
    for task in (t.id for t in pack.tasks if inside and t.id not in shared):
        lacking = (arm for arm in inside if (arm, task) not in scored)
        yield f"- Left out: {task}. No scored run by {', '.join(lacking)}."
    yield from _not_compared(scores, inside)


def _not_compared(scores: Sequence[ArmScore], inside: Sequence[str]) -> Iterator[str]:
    for score in scores:
        if score.kept_out:
            yield (
                f"- **{score.arm} is not compared**: {score.kept_out}. Its other runs alone would "
                "flatter it."
            )
        elif inside and score.arm not in inside:
            yield f"- **{score.arm} is not compared**: it has no scored run."


def _table(scores: Sequence[ArmScore]) -> Iterator[str]:
    if inside := [s for s in scores if s.runs]:
        yield (
            "| Arm | Mean task resolution | Mean if invalid runs are losses | Resolved runs | 95% range | Value per $ | Cost per solve | Cost | Median time "
            "| Median build wait | Invalid (all tasks) |"
        )
        yield "|---|---|---|---|---|---|---|---|---|---|---|"
        yield from map(_line, inside)
        yield ""


def _gap(pack: Pack, rows: Sequence[Row], first: str, second: str) -> str:
    d, out = compare(pack, rows, first, second), kept_out(rows)
    if why := [f"{arm} is {out[arm]}" for arm in (first, second) if arm in out]:
        return f"- {first} and {second} are not compared: {', '.join(why)}."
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
        *_table(scores),
        *_coverage(pack, rows, scores),
        *itertools.chain.from_iterable(map(_notes, scores)),
        *differences(pack),
        *(_gap(pack, rows, a.arm, b.arm) for a, b in itertools.combinations(scores, 2)),
        "",
        "Mean task resolution is the mean of the tasks' own rates, and the range is about it. The mean beside it takes a trial as lost if any run in it ended without a valid result. Value per $ is the weight of the resolved tasks divided by the list price of the "
        "runs in the table. Of two numbers about money, the second one is for that mean, with the price of the invalid sessions. Ranges come from resampling whole tasks; with few tasks they are too narrow.",
        "",
    ]
    return "\n".join(lines)
