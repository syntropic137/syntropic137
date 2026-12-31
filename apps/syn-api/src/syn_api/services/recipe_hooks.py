"""Apply a recipe's hooks to the agent of a phase, or refuse the phase (ADR-081 D7).

The bundle is compiled here, outside of the container, for the harness that was found inside.
The agent only reads it.
"""

from __future__ import annotations

import json
import logging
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
    WORKSPACE_TMPDIR,
)

if TYPE_CHECKING:
    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeRequest
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.phase import Container, PhaseHooks

logger = logging.getLogger(__name__)

_PROBE_LIMIT_S = 60

# The directories of PATH that this user cannot write to, and the Python in them. The user is
# the agent's too, so what is left is what the agent cannot replace.
#
# The first line is where the agent could put another program of the harness's name ($1) before
# the real one, or nothing. It is asked once, and it holds for the whole phase: the agent of a
# first attempt could otherwise leave a program for the second one.
_OUT_OF_REACH = """
is_open() {
  case $1 in (/*) p=$1;; (*) return 0;; esac
  while [ -n "$p" ] && [ ! -e "$p" ]; do p=${p%/*}; done
  [ -w "${p:-/}" ]
}
set -f; IFS=:; safe=; open=; found=
for d in $PATH; do
  if is_open "$d"; then [ -n "$found" ] || open=${open:-${d:-.}}; continue; fi
  [ ! -d "$d" ] || safe=$safe:$d
  if [ -z "$found" ] && [ -f "$d/$1" ] && [ -x "$d/$1" ]; then
    found=$d/$1; [ ! -w "$found" ] || open=${open:-$d}
  fi
done
unset IFS; PATH=${safe#:}
printf '%s\\n' "$open" "$PATH"; command -v python3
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
            temporary=str(WORKSPACE_TMPDIR),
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
    look = ["sh", "-c", _OUT_OF_REACH, "sh", request.provider]
    found = await workspace.execute(look, timeout_seconds=_PROBE_LIMIT_S)
    where_open, programs, python = (*found.stdout.split("\n"), "", "")[:3]
    if where_open:
        msg = (
            f"the agent could put another `{request.provider}` into {where_open}, which its PATH "
            "names before the real one, and that would run without the hooks"
        )
        raise RecipeUnavailableError(msg)
    if found.exit_code != 0 or not python:
        msg = "the workspace has no python3 that the agent cannot replace, which hooks need"
        raise RecipeUnavailableError(msg)
    # By its name, as the agent is started.
    asked = await workspace.execute([request.provider, "--version"], timeout_seconds=_PROBE_LIMIT_S)
    # "2.1.358 (Claude Code)". What is no version is refused by whoever compares it.
    words = asked.stdout.split() if asked.exit_code == 0 else []
    return HooksPlan(Path(directory), words[0] if words else "no version", programs, python)


class HooksRecord:
    """``hooks.json`` beside the job's other records: which hooks, and how far the job got.

    ``compiled``, then ``agent_started``, then ``ended``. An agent that never started did nothing
    to its hooks, so there is no answer then to whether they stayed intact.
    """

    def __init__(self, place: Path, request: RecipeRequest, hooks: PhaseHooks) -> None:
        self.bundle = hooks
        self.applied = AppliedHooks(
            recipe=request.recipe,
            harness_version=hooks.version,
            digest=hooks.digest,
            hooks=hooks.hooks,
            exit_gates_not_run=hooks.exit_gates,
        )
        self._file = place / "hooks.json"
        self._has_agent = False
        self._write({"stage": "compiled"})

    async def agent_started(self) -> None:
        """Once for each attempt, when its process has been seen."""
        self._has_agent = True
        self._write({"stage": "agent_started"})

    def ended(self) -> None:
        if not self._has_agent:
            return
        is_intact = self.bundle.is_intact()
        self._write({"stage": "ended", "intact_at_the_end": is_intact})
        if not is_intact:
            logger.error("The hooks of a phase were changed while it ran, see %s", self._file)

    def _write(self, reached: dict[str, str | bool]) -> None:
        self._file.write_text(json.dumps(asdict(self.applied) | reached) + "\n")
