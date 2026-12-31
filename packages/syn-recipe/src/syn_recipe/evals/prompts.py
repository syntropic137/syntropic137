"""What every arm is told: the task in the same words, and the project's own instructions."""

from __future__ import annotations

import shlex
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path

    from syn_recipe.evals.pack import Task


def project_instructions(workspace: Path) -> Path | None:
    """The project's AGENTS.md. For an agent, a link out of its workspace leads nowhere."""
    path = workspace / "AGENTS.md"
    is_inside = path.resolve().is_relative_to(workspace.resolve())
    return path if is_inside and path.is_file() and path.stat().st_size else None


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
