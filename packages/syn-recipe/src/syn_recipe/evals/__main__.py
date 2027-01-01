"""``python -m syn_recipe.evals``: check a pack's tasks, run and judge trials, print a scorecard."""

from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.bundle import LaunchRefusedError
from syn_recipe.evals import harness, homes
from syn_recipe.evals.grading import KeptReportError, NoVerdictError, UnusableTaskError
from syn_recipe.evals.judge import JudgeRefusedError, judge_runs, scan_with
from syn_recipe.evals.judgements import opinion, read_judgements
from syn_recipe.evals.pack import Arm, Pack, Task, load_pack
from syn_recipe.evals.runner import (
    ExperimentChangedError,
    Runner,
    exclusive,
    read_rows,
    unfinished,
)
from syn_recipe.evals.sandbox import Bubblewrap, Host, SandboxError
from syn_recipe.evals.scorecard import BadRowsError, one_line, render
from syn_recipe.evals.trees import GitError
from syn_recipe.loader import RecipeError, load_recipe

if TYPE_CHECKING:
    from collections.abc import Sequence


_STOPS = (
    KeptReportError,
    LaunchRefusedError,
    *(RecipeError, BadRowsError, UnusableTaskError, NoVerdictError),
    *(ExperimentChangedError, SandboxError, GitError, JudgeRefusedError),
)


def _positive(text: str) -> int:
    number = int(text)
    if number < 1:
        msg = f"{number} is less than 1"
        raise argparse.ArgumentTypeError(msg)
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m syn_recipe.evals", description=__doc__)
    parser.add_argument("action", choices=["check", "run", "judge", "score"])
    parser.add_argument("pack", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="where rows and trials are kept")
    parser.add_argument("--recipe", type=Path, help="for check and run")
    parser.add_argument("--clone", type=Path, help="a clone of the pack's repository, same")
    parser.add_argument("--arm", action="append", help="only this arm (repeatable)")
    parser.add_argument("--task", action="append", help="only this task (repeatable)")
    parser.add_argument("--trials", type=_positive, help="fewer trials than the pack asks for")
    parser.add_argument(
        "--agent-env", action="append", default=[], help="variable the agent gets (repeatable)"
    )
    parser.add_argument(
        "--agent-secret", action="append", default=[], help="same, for a credential"
    )
    parser.add_argument(
        "--redact", action="append", default=[], help="other credential to hide from the agent"
    )
    parser.add_argument(
        "--build-env", action="append", default=[], help="variable for the build tool (repeatable)"
    )
    parser.add_argument(
        "--build-secret", action="append", default=[], help="same, for a credential"
    )
    parser.add_argument("--codex-login", type=Path, help="auth.json, copied for Codex arms alone")
    parser.add_argument(
        "--expose", type=Path, action="append", default=[], help="path the agent can read"
    )
    parser.add_argument(
        "--judge", action="append", default=[], help="for judge: HARNESS:MODEL (repeatable)"
    )
    parser.add_argument(
        "--scan", type=Path, help="for judge: program that ends with 1 if stdin holds a login"
    )
    return parser


def _unknown(asked: list[str] | None, known: Sequence[Task | Arm]) -> list[str]:
    names = {str(item.id) for item in known}
    return [name for name in asked or () if name not in names]


def _chosen[T: (Task, Arm)](asked: list[str] | None, known: Sequence[T]) -> list[T]:
    """All of them, unless some were asked for."""
    return [item for item in known if not asked or item.id in asked]


def _run(args: argparse.Namespace) -> int:
    pack = load_pack(args.pack)
    if args.action == "score":
        return _score(args, pack)
    _refuse_unknown(args, pack)
    tasks, arms = _chosen(args.task, pack.tasks), _chosen(args.arm, pack.arms)
    if args.action == "judge":
        return _judge(args, pack, tasks, arms)
    runner = _runner(args, pack)
    limit = pack.protocol.trials_per_arm
    with exclusive(args.out):
        # First of all, because what follows can stop, or find that there is nothing to do.
        if (runner.out / "experiment.json").exists():
            runner.claim()
            homes.clear(runner.out)
        if args.action == "check":
            return _check(runner, tasks)
        _run_trials(runner, tasks, arms, min(args.trials or limit, limit))
    return 0


def _score(args: argparse.Namespace, pack: Pack) -> int:
    rows = read_rows(args.out)
    print(render(pack, rows))
    if said := opinion(pack, rows, read_judgements(args.out, pack)):
        print(said)
    if lost := unfinished(args.out):
        print(f"{lost} sessions were interrupted. What they cost is not known.")
    return 0


def _judge(args: argparse.Namespace, pack: Pack, tasks: list[Task], arms: list[Arm]) -> int:
    if not (args.clone and (args.out / "experiment.json").exists()):
        msg = "judge needs --clone, and an --out with runs in it"
        raise JudgeRefusedError(msg)
    scan = scan_with(args.scan) if args.scan else None
    with exclusive(args.out):
        homes.clear(args.out)
        ok = judge_runs(pack, args.clone, args.out, args.judge, scan=scan, arms=arms, tasks=tasks)
    return 0 if ok else 1


def _refuse_unknown(args: argparse.Namespace, pack: Pack) -> None:
    unknown = _unknown(args.task, pack.tasks) + _unknown(args.arm, pack.arms)
    if unknown:
        msg = f"not in {pack.name}: {', '.join(unknown)}"
        raise RecipeError(msg)


def _runner(args: argparse.Namespace, pack: Pack) -> Runner:
    if not (args.recipe and args.clone):
        msg = f"{args.action} needs --recipe and --clone"
        raise RecipeError(msg)
    host = Host(
        Bubblewrap(tuple(args.expose)),
        tuple(args.agent_env),
        tuple(args.agent_secret),
        args.codex_login,
        tuple(args.redact),
        tuple(args.build_env),
        tuple(args.build_secret),
    )
    return Runner(pack, load_recipe(args.recipe), args.clone, args.out, host, args.pack)


def _check(runner: Runner, tasks: list[Task]) -> int:
    bad = 0
    for task in tasks:
        try:
            kept = len(runner.reference(task).must_still_pass)
            print(f"{task.id}: usable, {kept} tests must still pass", flush=True)
        except UnusableTaskError as err:
            bad += 1
            print(f"UNUSABLE {err}", flush=True)
    return 1 if bad else 0


def _run_trials(runner: Runner, tasks: list[Task], arms: list[Arm], trials: int) -> None:
    harness.refuse_early(arms, runner.recipe, runner.host)
    # All of them first: a task that cannot be used should not show up between paid sessions.
    for task in tasks:
        if not all(runner.is_done(task, arm, n + 1) for arm in arms for n in range(trials)):
            runner.prepare(task)
    # Trial by trial, so an interrupted run leaves every arm about equally far.
    for trial, task, arm in itertools.product(range(1, trials + 1), tasks, arms):
        if not runner.is_done(task, arm, trial):
            row = runner.run_trial(task, arm, trial)
            print(f"{arm.id} {task.id} #{trial}: {row.outcome} {one_line(row.detail)}", flush=True)


def main() -> None:
    try:
        sys.exit(_run(_parser().parse_args()))
    except _STOPS as err:
        sys.exit("\n".join((f"stopped: {err}", *getattr(err, "__notes__", ()))))


if __name__ == "__main__":
    main()
