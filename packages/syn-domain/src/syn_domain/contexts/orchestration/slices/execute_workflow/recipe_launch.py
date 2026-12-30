"""Give a phase's agent the recipe that the phase names (ADR-082)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    RecipeRequest,
    RecipeUnavailableError,
)

if TYPE_CHECKING:
    from collections.abc import Iterable
    from contextlib import AsyncExitStack

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
        ExecutablePhase,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
        RecipeToolsPort,
        ServedRecipe,
    )

# A recipe is written for any place that runs it, and only the phase knows about this one.
_THE_PHASE_COUNTS = (
    "What follows is your task in this phase. Where it says something else than the instructions "
    "above, for example about where your work goes, do what the task says."
)


@dataclass(frozen=True)
class ServedLaunch:
    """What a served recipe changes about how the agent is started."""

    recipe: ServedRecipe

    @property
    def environment(self) -> dict[str, str]:
        return {"PATH": self.recipe.search_path}

    def prompt(self, task: str) -> str:
        return f"{self.recipe.instructions.strip()}\n\n---\n\n{_THE_PHASE_COUNTS}\n\n{task}"


async def require_recipe(
    tools: RecipeToolsPort | None,
    phase_id: str,
    recipe: str,
    provider: str,
    repositories: int | None,
) -> None:
    """Refuse a phase that could not have its recipe, before anything of its workflow runs.

    ``repositories`` is how many the execution has, or None where nobody knows yet.
    """
    where = f"phase '{phase_id}' names the recipe '{recipe}'"
    if tools is None:
        msg = f"{where}, and this deployment has no recipes (SYN_RECIPES_DIR)"
        raise RecipeUnavailableError(msg)
    if repositories not in (None, 1):
        msg = f"{where}, which needs exactly one repository, and has {repositories}"
        raise RecipeUnavailableError(msg)
    try:
        await tools.require(recipe, provider)
    except RecipeUnavailableError as err:
        msg = f"{where}: {err}"
        raise RecipeUnavailableError(msg) from err


async def require_recipes(
    tools: RecipeToolsPort | None, phases: Iterable[ExecutablePhase], repositories: int
) -> None:
    for phase in phases:
        if phase.recipe is not None:
            provider = phase.agent_config.provider
            await require_recipe(tools, phase.phase_id, phase.recipe, provider, repositories)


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
    )
    return ServedLaunch(await until.enter_async_context(tools.serve(request, workspace)))
