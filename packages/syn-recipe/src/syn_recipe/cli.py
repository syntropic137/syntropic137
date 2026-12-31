"""``syn-recipe``: check a recipe, compile it for a harness, call one of its tools."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import Layout
from syn_recipe.bundle import LaunchRefusedError, bundle_digest, compile_recipe
from syn_recipe.capabilities import Harness
from syn_recipe.loader import RecipeError, load_recipe
from syn_recipe.manifest import ExitClass
from syn_recipe.tools import InvalidCallError, call

EXIT_REFUSED = 2
_EXIT = {ExitClass.PASS: 0, ExitClass.FAIL: 1, ExitClass.REFUSED: EXIT_REFUSED}
EXIT_NO_ANSWER = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="syn-recipe", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="validate hooks and tools")
    check.add_argument("recipe", type=Path)

    build = sub.add_parser("compile", help="write a hook bundle for one harness")
    build.add_argument("recipe", type=Path)
    build.add_argument("--harness", type=Harness, choices=list(Harness), required=True)
    build.add_argument("--harness-version", required=True)
    build.add_argument("--bundle", type=Path, required=True)
    build.add_argument("--state", type=Path, required=True)
    build.add_argument("--workspace", type=Path, required=True)

    use = sub.add_parser("call", help="call one operation of a contracted tool")
    use.add_argument("recipe", type=Path)
    use.add_argument("tool")
    use.add_argument("operation")
    use.add_argument("inputs", nargs="*", metavar="NAME=VALUE")
    return parser


def _run(args: argparse.Namespace) -> int:
    recipe = load_recipe(args.recipe)
    if args.command == "check":
        hooks = len(recipe.hooks.hooks) if recipe.hooks else 0
        print(f"ok: {hooks} hooks, {len(recipe.tools)} tools")
        return 0
    if args.command == "compile":
        bundle, state, workspace = (
            str(p.resolve()) for p in (args.bundle, args.state, args.workspace)
        )
        launch = compile_recipe(
            recipe,
            ADAPTERS[args.harness],
            Layout(bundle, state, workspace),
            installed_version=args.harness_version,
            bundle_dir=args.bundle,
            workspace_dir=args.workspace,
        )
        out = {
            "argv": launch.argv,
            "env": dict(launch.env),
            "exit_gates": launch.exit_gates,
            "digest": bundle_digest(args.bundle),
        }
        print(json.dumps(out, indent=2))
        return 0
    pairs = [item.partition("=") for item in args.inputs]
    if any(not eq for _, eq, _ in pairs) or len({n for n, _, _ in pairs}) != len(pairs):
        msg = "inputs are NAME=VALUE, each name once"
        raise InvalidCallError(msg)
    result = call(recipe.tool(args.tool), args.operation, {n: v for n, _, v in pairs})
    print(json.dumps(result.as_json(), indent=2))
    return _EXIT.get(result.outcome, EXIT_NO_ANSWER)


def main() -> None:
    try:
        sys.exit(_run(_parser().parse_args()))
    except (RecipeError, InvalidCallError, LaunchRefusedError, FileExistsError) as err:
        print(f"syn-recipe: {err}", file=sys.stderr)
        sys.exit(EXIT_REFUSED)


if __name__ == "__main__":
    main()
