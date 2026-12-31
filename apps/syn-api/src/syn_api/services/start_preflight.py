"""What a stored workflow names has to be there before a trigger may start it (#1003)."""

from __future__ import annotations

from syn_api.services.recipe_tools import require_servable_recipes
from syn_api.services.skill_preflight import require_resolvable_skills
from syn_domain.contexts.orchestration import require_offered_providers


async def require_startable(workflow_id: str) -> None:
    """Every provider, skill and recipe that a stored workflow names can be had, or raise.

    A missing workflow is not this check's business: `handle()` raises
    `WorkflowNotFoundError` for it.
    """
    from syn_api._wiring import get_workflow_repository

    workflow = await get_workflow_repository().get_by_id(workflow_id)
    if workflow is not None:
        require_offered_providers(workflow.phases)
        await require_resolvable_skills(workflow)
        await require_servable_recipes(workflow)
