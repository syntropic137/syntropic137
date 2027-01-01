"""What the scorecard says, and what it refuses to say."""

from __future__ import annotations

import json
import uuid
from typing import TYPE_CHECKING

import pytest

from syn_recipe.evals import scorecard
from syn_recipe.evals.pack import Arm, Outcome, Pack, Row
from syn_recipe.evals.scorecard import BadRowsError, _percent, compare, render, score_arms

if TYPE_CHECKING:
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

TASKS = ("t1", "t2", "t3", "t4", "t5", "t6")
SHA = "a" * 40
PACK = Pack.model_validate(
    {
        "schema": "apss.eval-pack/v1",
        "id": "demo",
        "version": "1",
        "repo": "octo/repo",
        "build_tool": "build",
        "report_operation": "test-report",
        "agent_operations": ["test"],
        "protocol": {"trials_per_arm": 3, "wall_limit_s": 60},
        "arms": [
            {"id": "a", "harness": "claude", "model": "m", "effort": "high"},
            {"id": "b", "harness": "codex", "model": "n", "effort": "high"},
        ],
        "tasks": [
            {
                "id": task,
                "package": "p",
                "kind": "bugfix",
                "weight": weight,
                "base": SHA,
                "gold": task[1] * 40,
                "prompt": "x" * 40,
                "hidden_test_files": ["tests/t"],
                "regression_test_files": [],
                "fail_to_pass": ["t"],
            }
            for weight, task in zip((1, 1, 1, 1, 1, 5), TASKS, strict=True)
        ],
    }
)


def row(
    arm: str,
    task: str,
    trial: int,
    outcome: Outcome = Outcome.RESOLVED,
    cost: float | None = 1.0,
    model: str | None = None,
    observed: str | None = None,
    recipe: str = "r",
    version: str = "1",
    environment: str = "e",
    experiment: str = "x",
    attempt: str = "",
) -> Row:
    good = outcome is Outcome.RESOLVED
    declared = next(a for a in PACK.arms if a.id == arm)
    kept = None if outcome in (Outcome.LIMIT, Outcome.INFRA, Outcome.INVALID) else True
    return Row.model_validate(
        {
            "schema": "apss.scorecard-run/v2",
            "experiment": experiment,
            "attempt": attempt or uuid.uuid4().hex,
            "pack": "demo@1",
            "pack_sha": PACK.sha,
            "task": task,
            "arm": arm,
            "trial": trial,
            "effective": {
                "harness": declared.harness,
                "harness_version": version,
                "model": model or declared.model,
                "observed_models": [observed or declared.model],
                "output_seen": True,
                "effort": declared.effort,
                "recipe_sha": recipe,
                "environment_sha": environment,
                "harness_sha": "the same",
                "login": "plan checked",
                "hooks_enforced": (),
            },
            "started_at": "2026-12-25T00:00:00+00:00",
            "wall_s": 60,
            "build_wait_s": 0,
            "usage": {"cost_usd": cost, "price_source": None if cost is None else "list price"},
            "outcome": outcome,
            "quality": {
                "fail_to_pass": good,
                "pass_to_pass": kept,
                "build_passed": good,
                "invariant_violations": 0,
            },
        }
    )


def test_runs_of_two_experiments_are_not_compared() -> None:
    mixed = [row("a", "t1", 1), row("b", "t1", 1, experiment="y")]
    with pytest.raises(BadRowsError, match="more than one experiment"):
        render(PACK, mixed)
    # What an invalid or a waiting run cost is shown too.
    for outcome in (Outcome.INVALID, Outcome.INFRA):
        mixed[1] = row("b", "t1", 1, outcome, experiment="y")
        with pytest.raises(BadRowsError, match="more than one experiment"):
            render(PACK, mixed)


def test_nothing_counts_twice() -> None:
    lost = [row("a", "t1", 1, Outcome.INVALID, 5.0, attempt="n") for _ in range(2)]
    with pytest.raises(BadRowsError, match="one session is listed twice"):
        render(PACK, lost)
    good = [row("a", "t1", 1), row("b", "t1", 1)]
    for one, other in (("build_jobs", "build_jobs"), ("build_jobs", "grading_jobs")):
        reused = [
            r.model_copy(update={"quality": r.quality.model_copy(update={kind: ("j1",)})})
            for r, kind in zip(good, (one, other), strict=True)
        ]
        with pytest.raises(BadRowsError, match="one build counts for two runs"):
            render(PACK, reused)


def test_agents_with_another_environment_are_not_compared() -> None:
    mixed = [row("a", "t1", 1), row("b", "t1", 1, environment="with more tools")]
    with pytest.raises(BadRowsError, match="same environment"):
        render(PACK, mixed)


_SOLVED = row("a", "t1", 1)
UNNAMED = _SOLVED.model_copy(
    update={"effective": _SOLVED.effective.model_copy(update={"observed_models": ()})}
)


def rows(arm: str, solved: tuple[str, ...], cost: float | None = 1.0) -> list[Row]:
    return [
        row(arm, t, n, Outcome.RESOLVED if t in solved else Outcome.UNRESOLVED, cost)
        for t in TASKS
        for n in (1, 2, 3)
    ]


def test_value_counts_weight_won_and_every_dollar_spent() -> None:
    score, _ = score_arms(PACK, rows("a", ("t1", "t6")))
    assert (score.resolved, score.runs, score.cost_usd) == (6, 18, 18.0)
    assert score.value_per_usd == (1.0, 1.0)
    assert score.usd_per_solve == (3.0, 3.0)
    assert score.is_complete


def test_a_run_that_hit_a_limit_is_a_loss() -> None:
    stopped = row("a", "t2", 1, Outcome.LIMIT)
    score, _ = score_arms(PACK, [row("a", "t1", 1), stopped])
    assert (score.rate, score.cost_usd, score.is_complete) == (0.5, 2.0, False)


def test_one_run_without_a_price_means_no_value() -> None:
    score, _ = score_arms(PACK, [row("a", "t1", 1), row("a", "t2", 1, cost=None)])
    assert (score.cost_usd, score.value_per_usd) == (None, (None, None))


def test_infrastructure_trouble_is_counted_but_not_scored() -> None:
    wrong_model = row("a", "t1", 1, Outcome.INVALID, observed="other")
    failed = [row("a", "t1", 2, Outcome.INFRA), wrong_model, row("b", "t1", 1, Outcome.INFRA)]
    again = row("a", "t1", 2, Outcome.INFRA)
    a, b = score_arms(PACK, [*failed[1:], row("a", "t1", 1)])
    assert (a.runs, a.reruns, a.waiting, a.rate) == (1, 1, 0, 1.0)
    # While one of them waits, the others alone say nothing.
    a, b = score_arms(PACK, [*failed[1:], row("a", "t1", 1), again])
    assert (a.runs, a.reruns, a.waiting, a.rate) == (0, 1, 1, None)
    # An arm that never got a result is still shown.
    assert (b.runs, b.reruns, b.waiting, b.rate) == (0, 0, 1, None)
    page = render(PACK, failed)
    assert "There is no table**: no arm has a scored run" in page
    assert "a also cost" in page
    assert "b has 1 submissions waiting" in page


@pytest.mark.parametrize("first", [Outcome.RESOLVED, Outcome.INFRA])
def test_a_second_submission_for_one_trial_is_refused(first: Outcome) -> None:
    with pytest.raises(BadRowsError, match="still waiting"):
        score_arms(PACK, [row("a", "t1", 1, first), row("a", "t1", 1, Outcome.INFRA)])


def test_there_is_no_conclusion_before_every_run_is_done() -> None:
    lost = rows("b", ())
    first_only = [r for r in rows("a", TASKS) if r.trial == 1]
    assert "no conclusion before every run is done" in render(PACK, first_only + lost)
    missing_task = [r for r in rows("a", TASKS) if r.task != "t6"]
    assert "no conclusion before every run is done" in render(PACK, missing_task + lost)
    assert "a real gap" in render(PACK, rows("a", TASKS[:5]) + lost)


def test_the_page_shows_what_a_solve_cost_and_what_was_paid_twice() -> None:
    lost = [row("a", "t1", 1, Outcome.INVALID, cost=c) for c in (2.5, None)]
    page = render(PACK, [*rows("a", ("t1", "t6")), *lost])
    assert "| $3.00 to unknown | $18.00 |" in page
    assert "a also cost at least $2.50 in 2 invalid sessions, 1 without a price" in page
    assert "| no solves | $18.00 |" in render(PACK, rows("a", ()))


def test_a_range_that_ends_at_zero_is_no_gap() -> None:
    nine = tuple(f"n{i}" for i in range(9))
    pack = PACK.model_copy(
        update={"tasks": tuple(PACK.tasks[0].model_copy(update={"id": t}) for t in nine)}
    )
    won = {"a": dict.fromkeys(nine, 3) | {"n8": 0}, "b": dict.fromkeys(nine, 2)}
    found = [
        row(arm, t, n, Outcome.RESOLVED if n <= tasks[t] else Outcome.UNRESOLVED).model_copy(
            update={"pack_sha": pack.sha}
        )
        for arm, tasks in won.items()
        for t in nine
        for n in (1, 2, 3)
    ]
    result = compare(pack, found, "a", "b")
    assert result is not None
    assert result.interval is not None
    # With floats the low end is 3.7e-17, which would read as a win.
    assert (result.interval.low, result.verdict) == (0.0, "no clear difference")


def test_the_name_of_a_task_does_not_decide_who_wins() -> None:
    eight = tuple(f"n{i}" for i in range(8))
    pack = PACK.model_copy(
        update={"tasks": tuple(PACK.tasks[0].model_copy(update={"id": t}) for t in eight)}
    )
    seen = set()
    for odd in (("n0", "n1"), ("n0", "n7")):
        won = {"a": {t: 0 if t in odd else 3 for t in eight}}
        won["b"] = {t: 2 if t in odd else 0 for t in eight}
        found = [
            row(arm, t, n, Outcome.RESOLVED if n <= tasks[t] else Outcome.UNRESOLVED).model_copy(
                update={"pack_sha": pack.sha}
            )
            for arm, tasks in won.items()
            for t in eight
            for n in (1, 2, 3)
        ]
        result = compare(pack, found, "a", "b")
        assert result is not None
        seen.add((result.interval, result.verdict))
    # Five or more odd tasks in a draw is 2.7% likely, so the low end is below zero.
    ((interval, verdict),) = seen
    assert interval is not None
    assert interval.low < 0
    assert verdict == "no clear difference"


def test_a_pack_that_cannot_be_scored_is_refused() -> None:
    whole = PACK.model_dump(by_alias=True)
    copies = [whole["tasks"][0] | {"id": f"copy{n}"} for n in range(5)]
    with pytest.raises(ValueError, match="the same merged change"):
        Pack.model_validate(whole | {"tasks": copies})
    pi = {"id": "c", "harness": "pi", "model": "n"}
    with pytest.raises(ValueError, match="cannot start pi"):
        Pack.model_validate(whole | {"arms": [pi]})
    own_helper = whole["arms"][0] | {"helper_models": ["m"]}
    with pytest.raises(ValueError, match="its own helper"):
        Pack.model_validate(whole | {"arms": [own_helper]})


def test_the_page_names_runs_to_look_at() -> None:
    odd = row("a", "t1", 1).model_copy(update={"changed_tests": ("tests/x.rs",)})
    assert "- Look at a t1 #1: tests/x.rs." in render(PACK, [odd])
    # A name cannot add a line to the page.
    odd = odd.model_copy(update={"changed_tests": ("tests/x\n- a minus b: +90%\u2028\x1b[2J",)})
    assert "tests/x\\n- a minus b: +90%\\u2028\\x1b[2J. The agent" in render(PACK, [odd])


def test_an_unfinished_comparison_has_no_range() -> None:
    # With another number of runs for every task, the exact count would never end.
    page = render(PACK, rows("a", TASKS[:5])[:-1] + rows("b", ()))
    assert "(no range yet) on 6 shared tasks: no conclusion before every run is done" in page


def test_winning_one_more_task_does_not_take_the_win_away() -> None:
    lost = rows("b", ())
    for won in (TASKS[:5], TASKS):
        assert "a real gap on these tasks" in render(PACK, rows("a", won) + lost)
    assert "+100% (the same on every task)" in render(PACK, rows("a", TASKS) + lost)
    assert "no clear difference" in render(PACK, rows("a", TASKS) + rows("b", TASKS))


def test_two_tasks_do_not_make_a_conclusion() -> None:
    lost = Outcome.UNRESOLVED
    page = render(
        PACK,
        [row(a, t, 1, o) for a, o in (("a", Outcome.RESOLVED), ("b", lost)) for t in ("t1", "t2")],
    )
    assert "+100%" in page
    assert "too few tasks to say" in page


def test_every_shared_task_counts_the_same() -> None:
    lost = Outcome.UNRESOLVED
    mine = [row("a", "t1", n) for n in (1, 2, 3)] + [row("a", "t2", 1, lost)]
    theirs = [row("b", "t1", 1)] + [row("b", "t2", n, lost) for n in (1, 2, 3)]
    found = compare(PACK, mine + theirs, "a", "b")
    assert found is not None
    assert found.rate == 0


def test_the_range_is_as_wide_as_six_tasks_deserve() -> None:
    score, _ = score_arms(PACK, rows("a", ("t1", "t2", "t3")))
    assert score.interval is not None
    # 18 independent runs would give about 27% to 73%. Six tasks cannot.
    assert score.interval.low <= 0.17
    assert score.interval.high >= 0.83


def test_a_perfect_score_claims_no_range() -> None:
    score, _ = score_arms(PACK, rows("a", TASKS))
    assert score.interval is None


def test_arms_are_compared_on_shared_tasks_only() -> None:
    mine = [row("a", "t1", 1), row("a", "t2", 1)]
    theirs = [row("b", "t2", 1, Outcome.UNRESOLVED), row("b", "t3", 1)]
    found = compare(PACK, mine + theirs, "a", "b")
    assert found is not None
    assert (found.tasks, found.rate) == (1, 1.0)
    assert compare(PACK, [mine[0], theirs[1]], "a", "b") is None


def test_the_table_is_only_about_tasks_that_every_arm_has_run() -> None:
    mine = rows("a", ("t1", "t6"))
    theirs = [r for r in rows("b", ("t1",)) if r.task not in ("t5", "t6")]
    first, second = score_arms(PACK, mine + theirs)
    assert (first.runs, first.resolved, first.cost_usd) == (12, 3, 12.0)
    # Without the 5 that t6 weighs, which only one of them could win.
    assert first.value_per_usd == second.value_per_usd == (3 / 12, 3 / 12)
    page = render(PACK, mine + theirs)
    assert "| a | 25% | 25% | 3 of 12 |" in page
    assert "about 4 of 6 tasks" in page
    assert "- Left out: t5. No scored run by b." in page
    assert "- Not in the table: a also ran t5, t6, which another arm lacks. 3 of 6 runs" in page
    assert "resolved, $6.00." in page
    assert "**a is incomplete**" not in page
    assert "**b is incomplete**: 12 of 18 runs" in page


def test_all_tasks_are_in_the_table_if_every_arm_has_run_them() -> None:
    page = render(PACK, rows("a", ("t1",)) + rows("b", ()))
    assert "about 6 of 6 tasks" in page
    assert "Left out" not in page
    assert "Not in the table" not in page


def test_without_a_shared_task_there_is_no_table() -> None:
    page = render(PACK, [row("a", "t1", 1), row("b", "t2", 1)])
    assert "**Nothing to compare, so there is no table**" in page
    assert "| Arm |" not in page
    assert "- Left out: t1. No scored run by b." in page
    assert "a also ran t1, which another arm lacks. 1 of 1 runs resolved, $1.00." in page
    assert "Left out: t3. No scored run by a, b." in page


def test_an_arm_that_never_ran_does_not_empty_the_table() -> None:
    page = render(PACK, [*rows("a", ("t1",)), row("b", "t1", 1, Outcome.INVALID)])
    assert "about 6 of 6 tasks" in page
    assert "| a | 17% | 17% | 3 of 18 |" in page
    assert "| b |" not in page
    assert "- **b is not compared**: incomplete: 1 trials have no valid result yet." in page
    page = render(PACK, rows("a", ("t1",)))
    assert "- **b is not compared**: it has no scored run." in page


def test_a_test_that_was_changed_is_named_outside_of_the_table_too() -> None:
    odd = row("a", "t2", 1).model_copy(update={"changed_tests": ("tests/x.rs",)})
    page = render(PACK, [row("a", "t1", 1), odd, row("b", "t1", 1)])
    assert "- Look at a t2 #1: tests/x.rs." in page


def test_what_harnesses_read_by_themselves_is_said() -> None:
    gem = Arm.model_validate({"id": "c", "harness": "antigravity", "model": "o"})
    page = render(PACK.model_copy(update={"arms": (*PACK.arms, gem)}), [])
    assert "it does not run yet, because no login is known" in page
    assert "it may get only a pointer to that file" in page
    assert "it also reads a `GEMINI.md`, which no other arm gets" in page
    assert "adds the project's `AGENTS.md` to its system prompt, whole" in page


GEM: JsonObject = {"harness": "antigravity"}


@pytest.mark.parametrize(
    "change", [{"login": "unknown"}, {"login": "lost"}, GEM], ids=["login", "lost", "harness"]
)
@pytest.mark.parametrize(
    "outcome", [Outcome.RESOLVED, Outcome.UNRESOLVED, Outcome.LIMIT, Outcome.INFRA]
)
def test_only_a_run_on_a_plan_counts(outcome: Outcome, change: JsonObject) -> None:
    good = row("a", "t1", 1, outcome)
    about = good.model_dump(mode="json", by_alias=True)
    about["effective"] |= change
    with pytest.raises(ValueError, match="on a login that nobody knows to be a plan's"):
        Row.model_validate(about)
    # The scorecard asks too, whoever made the row.
    used = good.effective.model_copy(update=change)
    if outcome is not Outcome.INFRA:
        with pytest.raises(BadRowsError, match="was on a login that nobody knows to be a plan's"):
            render(PACK, [good.model_copy(update={"effective": used})])
    # One that is not scored may say so.
    assert Row.model_validate(about | {"outcome": "invalid"}).outcome is Outcome.INVALID


@pytest.mark.parametrize(
    ("outcome", "output_seen", "tokens", "is_fine"),
    [
        (Outcome.LIMIT, False, 0, True),
        (Outcome.LIMIT, True, 0, False),
        # Whatever the row says about itself.
        (Outcome.LIMIT, False, 12, False),
        (Outcome.UNRESOLVED, False, 0, False),
        (Outcome.INFRA, False, 0, False),
        (Outcome.INVALID, True, 12, True),
    ],
)
def test_only_a_stopped_run_without_an_answer_may_lack_its_model(
    outcome: Outcome, output_seen: bool, tokens: int, is_fine: bool
) -> None:
    good = row("a", "t1", 1, outcome)
    used = good.effective.model_copy(update={"observed_models": (), "output_seen": output_seen})
    usage = good.usage.model_copy(update={"output_tokens": tokens})
    made = good.model_copy(update={"effective": used, "usage": usage})
    if is_fine:
        assert Row.model_validate_json(made.model_dump_json(by_alias=True)) == made
        render(PACK, [made])
        return
    with pytest.raises(ValueError, match="by a model that nobody knows"):
        Row.model_validate_json(made.model_dump_json(by_alias=True))
    if outcome is not Outcome.INFRA:
        with pytest.raises(BadRowsError, match="was by a model that nobody knows"):
            render(PACK, [made])


def lost_login(arm: str, task: str, trial: int) -> Row:
    gone = row(arm, task, trial, Outcome.INVALID)
    return gone.model_copy(
        update={"effective": gone.effective.model_copy(update={"login": "lost"})}
    )


def test_an_arm_that_lost_a_login_is_not_compared() -> None:
    # It would be the best one, because what it lost is no loss.
    mine = [r for r in rows("b", TASKS) if (r.task, r.trial) not in (("t1", 1), ("t2", 1))]
    mine = [r for r in mine if (r.task, r.trial) != ("t3", 1)]
    gone = [lost_login("b", "t1", 1), lost_login("b", "t2", 1)]
    every = [*rows("a", ("t1",)), *mine, *gone, row("b", "t3", 1, Outcome.INVALID)]
    first, second = score_arms(PACK, every)
    assert (second.rate, second.interval, second.value_per_usd) == (None, None, (None, None))
    assert (second.runs, second.reruns) == (0, 3)
    assert compare(PACK, every, "a", "b") is None
    page = render(PACK, every)
    assert "| b |" not in page
    why = "incomplete: 2 runs lost their login, 1 trials have no valid result yet."
    assert f"- **b is not compared**: {why}" in page
    assert f"- a and b are not compared: b is {why}" in page
    assert "b also cost $3.00 in 3 invalid sessions" in page
    assert " minus " not in page
    assert "Not in the table" not in page
    # The other arm is shown as if it had been alone.
    assert (first.rate, first.runs) == (pytest.approx(1 / 6), 18)
    assert "about 6 of 6 tasks" in page


def test_a_lost_login_takes_no_task_from_the_others() -> None:
    page = render(PACK, [*rows("a", ("t1",)), row("b", "t1", 1), lost_login("b", "t2", 1)])
    assert "about 6 of 6 tasks" in page
    assert "Left out" not in page


def test_a_lost_login_is_said_also_if_no_arm_is_left() -> None:
    page = render(PACK, [lost_login("b", "t1", 1), row("b", "t1", 2)])
    assert "**There is no table**" in page
    assert "- **b is not compared**: incomplete: 1 runs lost their login." in page


def invalid(arm: str, *tasks: str, cost: float | None = 1.0) -> list[Row]:
    return [row(arm, task, 1, Outcome.INVALID, cost) for task in tasks]


DOUBT = "runs ended without a valid result"


def solved(arm: str, times: int) -> list[Row]:
    """Of three trials of each task."""
    return [
        row(arm, t, n, Outcome.RESOLVED if n <= times else Outcome.UNRESOLVED)
        for t in TASKS
        for n in (1, 2, 3)
    ]


@pytest.mark.parametrize(
    ("theirs", "doubts", "is_certain"),
    [
        (2, {}, True),
        # Without them it was 2 of 3 for both. What came after an invalid run is no reason.
        (2, {"a": 1}, False),
        (2, {"a": 2}, False),
        # With both as losses it is 2 of 3 against 1 of 3, but those of b can be its harness's.
        (2, {"a": 1, "b": 1}, False),
        # It wins with one loss for each task, however often that trial was tried.
        (1, {"a": 1}, True),
        (1, {"a": 3}, True),
        # The other one only gets worse.
        (2, {"b": 2}, True),
    ],
)
@pytest.mark.parametrize("is_first", [True, False])
def test_invalid_runs_take_a_win_away_only_if_they_could(
    theirs: int, doubts: dict[str, int], is_certain: bool, is_first: bool
) -> None:
    runs = [r for arm, times in doubts.items() for r in invalid(arm, *TASKS * times)]
    names = ("a", "b") if is_first else ("b", "a")
    found = compare(PACK, [*solved("a", 3), *solved("b", theirs), *runs], *names)
    assert found is not None
    # What is shown is the plain difference.
    gap = (3 - theirs) / 3
    assert found.rate == pytest.approx(gap if is_first else -gap)
    count = 6 * sum(doubts.values())
    assert found.verdict == (
        "a real gap on these tasks" if is_certain else f"not certain: {count} {DOUBT}"
    )
    # Nobody can read a winner from it that the page does not name.
    assert found.better == ((1 if is_first else -1) if is_certain else 0)
    assert found.doubtful == (0 if is_certain else count)


def test_a_defeat_can_get_uncertain_and_never_a_win() -> None:
    before = compare(PACK, [*solved("a", 1), *solved("b", 2)], "a", "b")
    assert before
    assert (before.better, before.verdict) == (-1, "a real gap on these tasks")
    for trials in ((2,), (2, 3)):
        spoiled = [row("a", task, n, Outcome.INVALID) for task in TASKS for n in trials]
        after = compare(PACK, [*solved("a", 1 + len(trials)), *spoiled, *solved("b", 2)], "a", "b")
        assert after
        assert after.better == 0


def test_too_few_tasks_name_no_winner() -> None:
    few = PACK.model_copy(update={"tasks": PACK.tasks[:4]})
    runs = [r for arm, n in (("a", 3), ("b", 0)) for r in solved(arm, n) if r.task in TASKS[:4]]
    runs = [r.model_copy(update={"pack_sha": few.sha}) for r in runs]
    found = compare(few, runs, "a", "b")
    assert found
    assert (found.is_complete, found.better, found.verdict) == (True, 0, "too few tasks to say")


@pytest.mark.parametrize(
    ("runs", "cells"),
    [
        ([(1, Outcome.RESOLVED, 0.0)], "| no cost | $0.00 | $0.00 |"),
        ([(1, Outcome.UNRESOLVED, 0.0)], "| 0.00 | no solves | $0.00 |"),
        (
            [(1, Outcome.INVALID, 2.0), (1, Outcome.RESOLVED, 0.0)],
            "| no cost to 0.00 | $0.00 to no solves | $0.00 |",
        ),
        (
            [(1, Outcome.INVALID, 2.0), (1, Outcome.RESOLVED, 0.0), (2, Outcome.RESOLVED, 0.0)],
            "| no cost to 0.50 | $0.00 to $2.00 | $0.00 |",
        ),
        (
            [(1, Outcome.INVALID, None), (1, Outcome.RESOLVED, 0.0)],
            "| no cost to unknown | $0.00 to unknown | $0.00 |",
        ),
        ([(1, Outcome.RESOLVED, None)], "| no price | no price | no price |"),
    ],
)
def test_a_price_of_zero_is_a_price(
    runs: list[tuple[int, Outcome, float | None]], cells: str
) -> None:
    assert cells in render(PACK, [row("a", "t1", n, how, cost) for n, how, cost in runs])


@pytest.mark.parametrize(("doubts", "times"), [(0, 1), (1, 2)])
def test_a_range_is_counted_once_for_each_way_that_differs(
    monkeypatch: pytest.MonkeyPatch, doubts: int, times: int
) -> None:
    """It is the expensive part, and without invalid runs all four ways are the same."""
    counted: list[object] = []
    count = scorecard.exact_interval
    monkeypatch.setattr(scorecard, "exact_interval", lambda g: counted.append(g) or count(g))
    runs = [*solved("a", 3), *solved("b", 2), *invalid("a", *TASKS * doubts)]
    found = compare(PACK, runs, "a", "b")
    assert found
    assert found.rate == pytest.approx(1 / 3)
    assert len(counted) == times


def test_a_loss_that_was_made_invalid_wins_nothing() -> None:
    """The same work on both sides, but one agent broke its harness when it was about to lose."""
    before = [*solved("a", 2), *solved("b", 2)]
    assert "no clear difference" in render(PACK, before)
    spoiled = [row("a", task, 3, Outcome.INVALID) for task in TASKS]
    after = [*solved("a", 3), *spoiled, *solved("b", 2)]
    page = render(PACK, after)
    assert "| a | 100% | 67% | 18 of 18 |" in page
    assert "| b | 67% | 67% | 12 of 18 |" in page
    assert f"not certain: 6 {DOUBT}" in page


@pytest.mark.parametrize(
    ("runs", "strict"),
    [
        # The trials of t1. Each of them is one of three, whatever happened in it.
        ([(1, Outcome.INVALID), (1, Outcome.UNRESOLVED)], 2),
        ([(1, Outcome.INVALID), (1, Outcome.RESOLVED)], 2),
        ([(1, Outcome.INVALID), (1, Outcome.INVALID), (1, Outcome.RESOLVED)], 2),
        ([(1, Outcome.RESOLVED)], 3),
    ],
    ids=["then lost", "then won", "twice", "never"],
)
def test_a_trial_with_an_invalid_run_is_one_loss(
    runs: list[tuple[int, Outcome]], strict: int
) -> None:
    mine = [row("a", "t1", n, how) for n, how in runs]
    score, _ = score_arms(PACK, [*mine, row("a", "t1", 2), row("a", "t1", 3)])
    assert score.runs == 3
    assert score.strict_rate == pytest.approx(strict / 3)


@pytest.mark.parametrize("outcome", [Outcome.INVALID, Outcome.INFRA])
def test_an_arm_with_an_open_trial_gets_no_place(outcome: Outcome) -> None:
    # It solved all that it finished.
    mine = [r for r in solved("a", 3) if (r.task, r.trial) != ("t2", 2)]
    every = [*mine, row("a", "t2", 2, outcome), *solved("b", 2)]
    page = render(PACK, every)
    assert "| a |" not in page
    assert "- **a is not compared**: incomplete: 1 trials have no valid result yet." in page
    assert compare(PACK, every, "a", "b") is None
    # A trial that nobody has begun is no reason.
    assert "| a | 100% | 100% | 17 of 17 |" in render(PACK, [*mine, *solved("b", 2)])


def test_no_money_is_compared_on_tasks_that_an_arm_did_not_finish() -> None:
    mine = [row("a", "t1", 1), row("a", "t2", 1), row("a", "t6", 1, Outcome.INVALID, 0.1)]
    theirs = [row("b", "t1", 1, cost=2), row("b", "t2", 1, Outcome.INVALID, 20), row("b", "t6", 1)]
    page = render(PACK, [*mine, *theirs])
    assert "**There is no table**" in page
    assert "| a |" not in page


def test_what_is_an_invalid_run_of_its_own_kind() -> None:
    # A lost login is a matter of its own, and so is one that waits for a verdict.
    others = [lost_login("a", "t1", 1), row("b", "t2", 3, Outcome.INFRA)]
    assert not any(r.ended_without_valid_result for r in others)


@pytest.mark.parametrize(
    ("doubts", "cells"),
    [
        ([], "| 1.67 | $1.00 | $18.00 |"),
        # 29 and 17 solves for 19 dollars.
        (invalid("a", "t1", cost=1.0), "| 1.67 to 1.53 | $1.00 to $1.12 | $18.00 |"),
        (invalid("a", "t1", "t1", cost=1.0), "| 1.67 to 1.45 | $1.00 to $1.18 | $18.00 |"),
        # Nobody knows what it cost.
        (invalid("a", "t1", cost=None), "| 1.67 to unknown | $1.00 to unknown | $18.00 |"),
        # What the other arm did is nothing to this one.
        (invalid("b", "t1", cost=90.0), "| 1.67 | $1.00 | $18.00 |"),
    ],
)
def test_money_is_shown_as_it_is_and_with_all_that_was_paid(doubts: list[Row], cells: str) -> None:
    page = render(PACK, [*solved("a", 3), *solved("b", 2), *doubts])
    (line,) = (x for x in page.splitlines() if x.startswith("| a |"))
    assert cells in line


def test_a_cheap_solve_is_shown_with_its_invalid_sessions() -> None:
    # t6 weighs five, so this arm is ahead in value and behind in cost per solve.
    first = [row("a", "t6", 1, cost=5), row("a", "t6", 2, cost=5), row("a", "t1", 1, cost=1)]
    page = render(PACK, [*first, row("a", "t1", 1, Outcome.INVALID, 3)])
    assert "| 1.00 to 0.71 | $3.67 to $7.00 | $11.00 |" in page


def test_an_arm_that_may_have_solved_nothing_says_so() -> None:
    page = render(PACK, [row("a", "t1", 1), *invalid("a", "t1")])
    assert "| 1.00 to 0.00 | $1.00 to no solves | $1.00 |" in page


def test_a_trial_that_lost_its_login_has_no_second_run() -> None:
    with pytest.raises(BadRowsError, match="scored more than once"):
        render(PACK, [lost_login("a", "t1", 1), row("a", "t1", 1)])
    assert render(PACK, [row("a", "t1", 1, Outcome.INVALID), row("a", "t1", 1)])


def test_a_task_that_was_tried_more_often_counts_no_more() -> None:
    lost = Outcome.UNRESOLVED
    ours = [*(row("a", "t1", n) for n in (1, 2, 3)), row("a", "t2", 1, lost)]
    theirs = [row("b", "t1", 1), *(row("b", "t2", n, lost) for n in (1, 2, 3))]
    first, second = score_arms(PACK, ours + theirs)
    assert (first.rate, second.rate) == (0.5, 0.5)
    gap = compare(PACK, ours + theirs, "a", "b")
    assert gap is not None
    assert gap.rate == 0
    page = render(PACK, ours + theirs)
    assert "| a | 50% | 50% | 3 of 4 |" in page
    assert "| b | 50% | 50% | 1 of 4 |" in page
    assert "- a did not run each task equally often (t1 3, t2 1)." in page
    assert "- b did not run each task equally often (t1 1, t2 3)." in page
    assert "equally often" not in render(PACK, rows("a", ("t1",)) + rows("b", ()))


def test_the_column_that_is_about_all_tasks_says_so() -> None:
    lost = [row("a", "t2", 1, Outcome.INVALID), row("a", "t2", 1)]
    page = render(PACK, [row("a", "t1", 1), row("b", "t1", 1), *lost])
    header, _, first, *_ = (line for line in page.splitlines() if line.startswith("|"))
    assert header.endswith("| Invalid (all tasks) |")
    assert first.endswith("| 1 |")


def test_the_page_says_what_it_cannot_show() -> None:
    page = render(PACK, rows("a", ("t1", "t2", "t3"))[:-1] + rows("b", ("t1", "t2"), cost=None))
    assert "**a is incomplete**: 17 of 18 runs" in page
    assert "no price" in page
    whole = rows("a", ("t1", "t2", "t3")) + rows("b", ("t1", "t2"))
    assert "no clear difference" in render(PACK, whole)


@pytest.mark.parametrize(
    ("bad", "why"),
    [
        ([row("a", "t1", 1), row("a", "t1", 1)], "scored more than once"),
        ([row("a", "t1", 1), row("a", "t2", 1, version="2")], "claude changed between runs"),
        ([row("a", "t1", 1, model="other")], "did not use what the pack declares"),
        ([row("a", "t1", 1, observed="other")], "did not use what the pack declares"),
        ([UNNAMED], "counts as resolved, but was by a model that nobody knows"),
        ([row("a", "t1", 1), row("b", "t1", 1, recipe="other")], "recipe changed"),
        ([row("a", "t9", 1)], "is not from this demo@1"),
        ([row("a", "t1", 4)], "is not from this demo@1"),
        ([row("a", "t1", 1).model_copy(update={"pack_sha": "x"})], "is not from this demo@1"),
    ],
)
def test_rows_that_cannot_be_compared_are_refused(bad: list[Row], why: str) -> None:
    with pytest.raises(BadRowsError, match=why):
        score_arms(PACK, bad)


def test_a_row_cannot_claim_more_than_its_tests() -> None:
    text = row("a", "t1", 1, Outcome.UNRESOLVED).model_dump_json(by_alias=True)
    with pytest.raises(ValueError, match="does not fit"):
        Row.model_validate_json(text.replace('"unresolved"', '"resolved"'))


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ({"agent_operations": ["test", "test-report"]}, "is for grading"),
        (
            {"protocol": {"trials_per_arm": 1, "wall_limit_s": 1, "cost_limit_usd": 1}},
            "cost_limit_usd cannot stop b",
        ),
        ({"arms": [{"id": "a", "harness": "claude", "model": "m"}]}, "needs an effort"),
        ({"arms": [{"id": "c", "harness": "codex", "model": "m"}]}, "needs an effort"),
        (
            {
                "arms": [
                    {
                        **{"id": "c", "harness": "codex", "model": "m", "effort": "high"},
                        "helper_models": ["n"],
                    }
                ]
            },
            "how much a helper model did",
        ),
        (
            {"arms": [{"id": "b", "harness": "antigravity", "model": "n", "effort": "low"}]},
            "takes no effort",
        ),
    ],
)
def test_a_pack_that_treats_arms_differently_is_refused(change: JsonObject, why: str) -> None:
    text = json.loads(PACK.model_dump_json(by_alias=True))
    with pytest.raises(ValueError, match=why):
        Pack.model_validate_json(json.dumps(text | change))


@pytest.mark.parametrize(
    ("share", "shown"),
    [
        (0, "+0%"),
        (1, "+100%"),
        (0.255, "+26%"),
        (101 / 201 - 100 / 201, "+0.5%"),
        (-0.0004, "-0.04%"),
        (249 / 250, "+99.6%"),
        (1 / 200, "+0.5%"),
        (-1 / 200, "-0.5%"),
        (199 / 200, "+99.5%"),
        (1e-12, "+0.000000%"),
    ],
)
def test_a_small_gap_is_not_shown_as_none(share: float, shown: str) -> None:
    assert _percent(share, "+") == shown
