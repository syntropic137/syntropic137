"""``python -m syn_recipe.evals``: check a pack's tasks, run trials, print the scorecard."""

from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.grading import KeptReportError, NoVerdictError, UnusableTaskError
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
    *(RecipeError, BadRowsError, UnusableTaskError, NoVerdictError),
    *(ExperimentChangedError, SandboxError, GitError),
)


def _positive(text: str) -> int:
    number = int(text)
    if number < 1:
        msg = f"{number} is less than 1"
        raise argparse.ArgumentTypeError(msg)
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m syn_recipe.evals", description=__doc__)
    parser.add_argument("action", choices=["check", "run", "score"])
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
    parser.add_argument("--agent-home", type=Path, help="copied into every agent's home")
    parser.add_argument(
        "--expose", type=Path, action="append", default=[], help="path the agent can read"
    )
    return parser


def _unknown(asked: list[str] | None, known: Sequence[Task | Arm]) -> list[str]:
    names = {str(item.id) for item in known}
    return [name for name in asked or () if name not in names]


def _run(args: argparse.Namespace) -> int:
    pack = load_pack(args.pack)
    if args.action == "score":
        print(render(pack, read_rows(args.out)))
        if lost := unfinished(args.out):
            print(f"{lost} sessions were interrupted. What they cost is not known.")
        return 0
    runner = _runner(args, pack)
    tasks = [t for t in pack.tasks if not args.task or t.id in args.task]
    arms = [a for a in pack.arms if not args.arm or a.id in args.arm]
    limit = pack.protocol.trials_per_arm
    with exclusive(args.out):
        if args.action == "check":
            return _check(runner, tasks)
        _run_trials(runner, tasks, arms, min(args.trials or limit, limit))
    return 0


def _runner(args: argparse.Namespace, pack: Pack) -> Runner:
    unknown = _unknown(args.task, pack.tasks) + _unknown(args.arm, pack.arms)
    if unknown:
        msg = f"not in {pack.name}: {', '.join(unknown)}"
        raise RecipeError(msg)
    if not (args.recipe and args.clone):
        msg = f"{args.action} needs --recipe and --clone"
        raise RecipeError(msg)
    host = Host(
        Bubblewrap(tuple(args.expose)),
        tuple(args.agent_env),
        tuple(args.agent_secret),
        args.agent_home,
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
        sys.exit(f"stopped: {err}")


if __name__ == "__main__":
    main()
