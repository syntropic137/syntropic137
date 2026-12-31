"""Apply a recipe's hooks to the agent of a phase, or refuse the phase (ADR-081 D7).

The bundle is compiled here, outside of the container, for the harness that was found inside.
The agent only reads it.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    AppliedHooks,
    RecipeUnavailableError,
)
from syn_shared.workspace_paths import (
    RECIPE_HOOKS_MOUNT,
    RECIPE_HOOKS_STATE_DIR,
    WORKSPACE_REPOS_DIR,
)

if TYPE_CHECKING:
    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeRequest
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.phase import Container, PhaseHooks

_PROBE_LIMIT_S = 60

# The directories of PATH that this user cannot write to, and the Python in them. The user is
# the agent's too, so what is left is what the agent cannot replace.
_OUT_OF_REACH = """
set -f; IFS=:; safe=
for d in $PATH; do case $d in (/*) [ -d "$d" ] && [ ! -w "$d" ] && safe=$safe:$d;; esac; done
unset IFS; PATH=${safe#:}
printf '%s\\n' "$PATH"; command -v python3
"""


@dataclass(frozen=True)
class HooksPlan:
    """What is known before the commit is: where the bundle goes, and what runs it."""

    directory: Path
    version: str
    programs: str
    python: str

    def container(self, repository: str, base: str) -> Container:
        from syn_recipe.phase import Container

        return Container(
            version=self.version,
            python=self.python,
            programs=self.programs,
            seen_at=str(RECIPE_HOOKS_MOUNT),
            state=str(RECIPE_HOOKS_STATE_DIR),
            project=str(WORKSPACE_REPOS_DIR / repository),
            base=base,
        )


async def plan_hooks(
    recipe: RecipeExtensions, request: RecipeRequest, workspace: ManagedWorkspace
) -> HooksPlan | None:
    """Look into the container. None if the recipe has no hooks."""
    if recipe.hooks is None:
        return None
    if request.may_delegate:
        msg = (
            f"the recipe '{request.recipe}' has hooks, and the phase may delegate to another CLI, "
            "which would run without them"
        )
        raise RecipeUnavailableError(msg)
    directory = workspace.isolation_handle.recipe_hooks_dir
    if directory is None:
        msg = (
            f"the recipe '{request.recipe}' has hooks, and this workspace has no place for them "
            "that the agent cannot write to"
        )
        raise RecipeUnavailableError(msg)
    asked = await workspace.execute([request.provider, "--version"], timeout_seconds=_PROBE_LIMIT_S)
    # "2.1.358 (Claude Code)". What is no version is refused by whoever compares it.
    words = asked.stdout.split() if asked.exit_code == 0 else []
    found = await workspace.execute(["sh", "-c", _OUT_OF_REACH], timeout_seconds=_PROBE_LIMIT_S)
    programs, _, python = found.stdout.strip().partition("\n")
    if found.exit_code != 0 or not python:
        msg = "the workspace has no python3 that the agent cannot replace, which hooks need"
        raise RecipeUnavailableError(msg)
    return HooksPlan(Path(directory), words[0] if words else "no version", programs, python)


def applied(request: RecipeRequest, hooks: PhaseHooks | None) -> AppliedHooks | None:
    if hooks is None:
        return None
    return AppliedHooks(
        recipe=request.recipe,
        harness_version=hooks.version,
        digest=hooks.digest,
        hooks=hooks.hooks,
        exit_gates_not_run=hooks.exit_gates,
    )


def write_record(place: Path, hooks: AppliedHooks, *, intact_at_the_end: bool | None) -> None:
    """Beside the job's other records. ``intact_at_the_end`` is None while the agent may run."""
    record = asdict(hooks) | {"intact_at_the_end": intact_at_the_end}
    (place / "hooks.json").write_text(json.dumps(record) + "\n")
