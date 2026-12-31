"""What an arm could not be given like the others. The scorecard says it, so nobody takes them for equal."""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping, Sequence

    from syn_recipe.evals.pack import Pack, Row

DIFFERENCES: Mapping[Harness, tuple[str, ...]] = {
    # code.claude.com/docs/en/cli-reference, and "When Claude Code reads AGENTS.md" in memory.
    Harness.CLAUDE: (
        "the runner adds the project's `AGENTS.md` to its system prompt, whole. From 2.1.277 on it "
        "can also read that file by itself, so it may see it twice. It does not get a `CLAUDE.md`",
    ),
    # antigravity.google/docs/rules and cli-reference.
    Harness.ANTIGRAVITY: (
        "it reads the project's `AGENTS.md` by itself, at most 24,000 bytes of it, and also a "
        "`GEMINI.md`, which no other arm gets",
        "it never says which model ran",
    ),
    Harness.CODEX: (
        "its shell commands also run in Codex's own sandbox. They can write to the workspace and "
        "to temporary directories, but not to its home or to `.git`",
        "it has no web search, helper agents, apps or plugins, because the recipe's hooks or the "
        "record of the model would miss them",
        "it reads the project's `AGENTS.md` by itself, at most 32,768 bytes of it, or an "
        "`AGENTS.override.md` in its place",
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


def unchecked_logins(pack: Pack, rows: Sequence[Row]) -> Iterator[str]:
    """Also for a pack with one harness: a scorecard may not promise what nobody checked."""
    for arm in pack.arms:
        if any(row.arm == arm.id and row.effective.login != "plan" for row in rows):
            yield (
                f"- Not checked: whether {arm.id} was logged in with a coding plan. "
                f"{arm.harness} did not say."
            )
