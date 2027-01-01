"""``python -m syn_recipe.jobs``: register a tool, or run a command that may use some."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from syn_recipe.bundle import tree_digest
from syn_recipe.evals.sandbox import python
from syn_recipe.evals.trees import GitError
from syn_recipe.http_manifest import HttpContract
from syn_recipe.jobs.http_call import CONNECTORS
from syn_recipe.jobs.registry import file_digest
from syn_recipe.jobs.run import Order, run
from syn_recipe.jobs.visual import Brief, is_in_the_way, read_criteria
from syn_recipe.jobs.visual_judge import Judge
from syn_recipe.loader import RecipeError, load_recipe, load_tool
from syn_recipe.manifest import Effects

EXIT_REFUSED = 2
EXIT_UNPROVEN = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m syn_recipe.jobs", description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    add = sub.add_parser("register", help="print the registry entry for an installed tool")
    add.add_argument("directory", type=Path)
    add.add_argument("--program", action="append", default=[], help="on PATH, that it starts")
    add.add_argument("--env", action="append", default=[], help="variable that it gets")
    add.add_argument(
        "--binds",
        choices=("workspace-commit", "none"),
        help="workspace-commit: it builds the job's files, the default for a program; none: it "
        "only answers, the default for protocol: http",
    )
    add.add_argument(
        "--allow",
        action="append",
        type=Effects,
        choices=list(Effects),
        help="only for protocol: http: effects that its operations may have (default: read-only)",
    )
    add.add_argument(
        "--may-return-files",
        action="store_true",
        help="you state that no picture or video of this tool can show a secret",
    )
    start = sub.add_parser("run", help="run a command with the tools of a recipe's agent")
    start.add_argument("recipe", type=Path)
    start.add_argument("--agent", default="main")
    start.add_argument("--registry", type=Path, required=True, help="the operator's file")
    start.add_argument("--repo", required=True, metavar="OWNER/NAME")
    start.add_argument("--clone", type=Path, required=True, help="a plain, full clone of it")
    start.add_argument("--base", required=True, help="the commit to start from")
    start.add_argument("--out", type=Path, required=True, help="a new directory for the job")
    start.add_argument("--wall-limit-s", type=float, default=3600)
    start.add_argument(
        "--client-python", default=python(), help="Python 3.11 or newer, where the command sees it"
    )
    start.add_argument(
        "--connectors",
        type=Path,
        default=CONNECTORS,
        help="for tools with protocol: http, the socket of the connectors that only a broker reaches",
    )
    start.add_argument(
        "--visual-criteria",
        type=Path,
        help="what the task wants to be seen, one in each line, for one surface: [NAME] WHAT",
    )
    start.add_argument("--judge", type=Path, help="program that shows pictures to a model")
    start.add_argument("--judge-maker", help="who made that model, for example openai")
    start.add_argument("command", nargs="+", help="after --")
    return parser


def _check_options(args: argparse.Namespace, *, is_http: bool) -> None:
    if args.allow and not is_http:
        msg = "--allow is only for a tool with protocol: http"
        raise RecipeError(msg)
    if args.may_return_files and is_http:
        msg = "--may-return-files is not for a tool with protocol: http"
        raise RecipeError(msg)


def _register(args: argparse.Namespace) -> int:
    tool = load_tool(args.directory.resolve())
    contract = tool.manifest.contract
    if contract is None:
        msg = f"{tool.directory} has no contract"
        raise RecipeError(msg)
    is_http = isinstance(contract, HttpContract)
    _check_options(args, is_http=is_http)
    programs = {name: shutil.which(name) for name in args.program}
    if missing := [name for name, found in programs.items() if not found]:
        msg = f"{missing[0]} is not on PATH"
        raise RecipeError(msg)
    entry = {
        "directory": str(tool.directory),
        "digest": tree_digest(tool.directory),
        "programs": {name: file_digest(Path(str(found))) for name, found in programs.items()},
        "binds": args.binds or ("none" if is_http else "workspace-commit"),
        "env": args.env,
    }
    if is_http:
        entry["allows"] = args.allow or [Effects.READ_ONLY]
    if args.may_return_files:
        entry["may_return_files"] = True
    # JSON is YAML too, so this can be the whole registry or a part of one.
    tools = {contract.id: entry}
    print(json.dumps({"schema": "syn137.tool-registry/v1", "tools": tools}, indent=2))
    return 0


def _run(args: argparse.Namespace) -> int:
    order = Order(
        recipe=load_recipe(args.recipe),
        agent=args.agent,
        registry=args.registry,
        repo=args.repo,
        clone=args.clone.resolve(),
        base=args.base,
        out=args.out.resolve(),
        command=tuple(args.command),
        wall_limit_s=args.wall_limit_s,
        client_python=args.client_python,
        connectors=args.connectors,
        brief=Brief(
            criteria=read_criteria(args.visual_criteria) if args.visual_criteria else (),
            judge=Judge.at(args.judge, args.judge_maker) if args.judge else None,
        ),
    )
    done = run(order)
    print(json.dumps(done, indent=2))
    # Also if only a step at its end failed: ``detail`` says which one.
    if done["exit_code"] != 0 or not done["commit"] or done["detail"]:
        return 1
    return 0 if done["passed"] and not is_in_the_way(done.get("visual")) else EXIT_UNPROVEN


def main() -> None:
    os.umask(0o022)
    args = _parser().parse_args()
    try:
        sys.exit(_register(args) if args.action == "register" else _run(args))
    except (RecipeError, GitError, FileExistsError) as err:
        print(f"refused: {err}", file=sys.stderr)
        sys.exit(EXIT_REFUSED)


if __name__ == "__main__":
    main()
