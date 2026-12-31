"""Give a phase's agent the recipe that the phase names (ADR-082)."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING

from syn_domain.contexts.agent_sessions import ObservationType
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    RecipeRequest,
    RecipeUnavailableError,
)

if TYPE_CHECKING:
    from contextlib import AsyncExitStack

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
        ExecutablePhase,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
        RecipeToolsPort,
        ServedRecipe,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
        ObservabilityRecorder,
    )

logger = logging.getLogger(__name__)

# A recipe is written for any place that runs it, and only the phase knows about this one.
_THE_PHASE_COUNTS = (
    "What follows is your task in this phase. Where it says something else than the instructions "
    "above, for example about where your work goes, do what the task says."
)


@dataclass(frozen=True)
class ServedLaunch:
    """What a served recipe changes about how the agent is started."""

    recipe: ServedRecipe

    def add_to(self, argv: list[str], environment: dict[str, str]) -> None:
        argv.extend(self.recipe.arguments)
        environment["PATH"] = self.recipe.search_path

    async def agent_started(self) -> None:
        """Best-effort, as every observer of a launch: the phase goes on under its hooks."""
        if self.recipe.on_launch is None:
            return
        try:
            await self.recipe.on_launch()
        except Exception:
            logger.warning("A recipe was not told that its agent started", exc_info=True)

    def prompt(self, task: str) -> str:
        return f"{self.recipe.instructions.strip()}\n\n---\n\n{_THE_PHASE_COUNTS}\n\n{task}"


async def serve_recipe(
    tools: RecipeToolsPort | None,
    phase: ExecutablePhase,
    workspace: ManagedWorkspace,
    until: AsyncExitStack[bool | None],
    repository_urls: list[str],
) -> ServedLaunch | None:
    """Open the tools of the phase's recipe ``until`` the phase ends. None if it names no recipe.

    An agent whose instructions name tools that do not answer would spend its budget on finding
    that out, so a phase that cannot have its recipe fails here.
    """
    if phase.recipe is None:
        return None
    where = f"phase '{phase.phase_id}' names the recipe '{phase.recipe}'"
    if tools is None:
        msg = f"{where}, and this deployment has no recipes"
        raise RecipeUnavailableError(msg)
    if len(repository_urls) != 1:
        msg = f"{where}, which needs exactly one repository, and has {len(repository_urls)}"
        raise RecipeUnavailableError(msg)
    request = RecipeRequest(
        recipe=phase.recipe,
        phase_id=phase.phase_id,
        provider=phase.agent_config.provider,
        repository_url=repository_urls[0],
        may_delegate=phase.agent_config.allow_delegation,
    )
    served = ServedLaunch(await until.enter_async_context(tools.serve(request, workspace)))
    if served.recipe.hooks is not None and served.recipe.hooks.exit_gates_not_run:
        logger.warning(
            "Phase %s runs with recipe %s, and its exit gates are not run: %s",
            phase.phase_id,
            phase.recipe,
            ", ".join(served.recipe.hooks.exit_gates_not_run),
        )
    return served


async def record_applied_hooks(
    writer: ObservabilityRecorder | None,
    workspace: ManagedWorkspace | None,
    served: ServedLaunch | None,
    *,
    session_id: str,
    phase_id: str,
) -> None:
    """Record on the session which hooks apply, and which exit gates nobody runs (ADR-081 D7).

    Lane 2 and best-effort: a failed write is logged, and the phase goes on under its hooks.
    """
    hooks = served.recipe.hooks if served is not None else None
    if writer is None or workspace is None or hooks is None or not session_id:
        return
    try:
        await writer.record_observation(
            session_id=session_id,
            observation_type=ObservationType.RECIPE_HOOKS,
            data=asdict(hooks),
            execution_id=workspace.execution_id,
            phase_id=phase_id,
            workspace_id=workspace.workspace_id,
        )
    except Exception:
        logger.warning("Failed to record the hooks of phase %s", phase_id, exc_info=True)
