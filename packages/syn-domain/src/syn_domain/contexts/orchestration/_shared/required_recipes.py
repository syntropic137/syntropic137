"""Refuse work whose phases could not have the recipes that they name (ADR-082)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeUnavailableError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
        ExecutablePhase,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeToolsPort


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
