"""What an arm could not be given like the others. The scorecard says it, so nobody takes them for equal."""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from syn_recipe.evals.pack import Pack

DIFFERENCES: Mapping[Harness, tuple[str, ...]] = {
    # code.claude.com/docs/en/memory, "When Claude Code reads AGENTS.md".
    Harness.CLAUDE: (
        "it does not get the project's `CLAUDE.md`. From 2.1.277 on it can read an `AGENTS.md`, "
        "and its documentation does not say if the runner's switch prevents that",
    ),
    # antigravity.google/docs/cli-best-practices, and the flags in its cli-reference.
    Harness.ANTIGRAVITY: (
        "it reads the project's `AGENTS.md` or `GEMINI.md` when it starts, and has no switch "
        "against that",
        "it never says which model ran",
    ),
    Harness.CODEX: (
        "its shell commands also run in Codex's own sandbox. They can write to the workspace and "
        "to temporary directories, but not to its home or to `.git`",
        "it has no web search, helper agents, apps or plugins, because the recipe's hooks or the "
        "record of the model would miss them",
        "it does not get the project's `AGENTS.md`",
        "no hook sees what it types into a command that already runs",
        "if a hook itself fails, the shell guard around it stops the call. Whether Codex would "
        "also stop it by itself depends on its version",
        "the model is the one that Codex asked for. Codex says so if the provider names another "
        "one, but not if it names none",
    ),
}


def differences(pack: Pack) -> Iterator[str]:
    """None between arms of one harness."""
    arms: dict[Harness, list[str]] = {}
    for arm in pack.arms:
        arms.setdefault(arm.harness, []).append(arm.id)
    if len(arms) < 2:
        return
    for which, names in arms.items():
        yield f"- **{', '.join(names)} did not run in quite the same way**, because of {which}:"
        yield from (f"  - {difference}." for difference in DIFFERENCES.get(which, ()))
