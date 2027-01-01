"""What every arm is told: the task in the same words, and the project's own instructions."""

from __future__ import annotations

import re
import shlex
from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness
from syn_recipe.evals import codex_flags
from syn_recipe.evals.grading import UnusableTaskError
from syn_recipe.evals.trees import git

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from syn_recipe.evals.pack import Pack, Task


# They cut off what is longer: antigravity.google/docs/rules, and `codex_flags`. For Claude Code no
# limit is documented.
MOST_INSTRUCTIONS: Mapping[Harness, int] = {
    Harness.ANTIGRAVITY: 24_000,
    Harness.CODEX: codex_flags.MOST_INSTRUCTIONS,
}


def project_instructions(workspace: Path) -> Path | None:
    """The project's AGENTS.md. For an agent, a link out of its workspace leads nowhere."""
    path = workspace / "AGENTS.md"
    is_inside = path.resolve().is_relative_to(workspace.resolve())
    return path if is_inside and path.is_file() and path.stat().st_size else None


def refuse_long_instructions(clone: Path, pack: Pack, task: Task) -> None:
    """Some arms would get less of them than others. A link inside of the project is followed."""
    limits = [MOST_INSTRUCTIONS[a.harness] for a in pack.arms if a.harness in MOST_INSTRUCTIONS]
    asked = f"{task.base}:AGENTS.md\n"
    said = git("cat-file", "--batch-check", "--follow-symlinks", cwd=clone, told=asked)
    found = re.fullmatch(r"[0-9a-f]+ blob ([0-9]+)\n?", said)
    if found and limits and int(found[1]) > min(limits):
        msg = (
            f"{task.id}: the project's AGENTS.md has {found[1]} bytes, and more than "
            f"{min(limits)} do not reach every arm"
        )
        raise UnusableTaskError(msg)


def prompt_for(task: Task, client: Path, operations: tuple[str, ...]) -> str:
    parts = [task.prompt.strip()]
    if task.interface:
        parts.append("Keep to these names:\n" + "\n".join(f"- {line}" for line in task.interface))
    test, *others = operations
    more = f"; {', '.join(f'`{name}`' for name in others)} work the same way" if others else ""
    parts.append(
        f"The change belongs in the package `{task.package}`. Do not compile here. To test the "
        f"files as they are now, run `{shlex.join([str(client), test])}`{more}. A build can take several minutes. "
        "Add or update tests for your change. You are done when the package's tests pass."
    )
    return "\n\n".join(parts)
