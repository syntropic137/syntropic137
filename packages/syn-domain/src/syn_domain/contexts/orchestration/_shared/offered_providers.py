"""The one gate in front of a provider that the platform knows but cannot run yet.

A workflow that names such a provider can be stored and read. No execution of it
begins: every way in (a start, a trigger, a resume) asks ``require_offered_providers``
before a run exists.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_domain.contexts._shared.start_refusal import WorkflowNotStartableError
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    ExecutablePhase,
)
from syn_shared.agents import AgentProvider

if TYPE_CHECKING:
    from collections.abc import Iterable

    from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
        PhaseDefinition,
    )

NOT_OFFERED_YET: dict[AgentProvider, str] = {
    AgentProvider.ANTIGRAVITY: (
        "the workspace image does not contain its CLI (agy) yet, and there is no "
        "approved way to give a workspace its login"
    ),
}
"""Why each provider here cannot run. Removing an entry opens it for every way in."""


class ProviderNotOfferedError(WorkflowNotStartableError):
    """A phase names a provider that this platform cannot run yet. The message says why."""

    def __init__(self, provider: str, reason: str, *, phase_id: str) -> None:
        super().__init__(
            f"Phase {phase_id!r} runs on provider '{provider}', which cannot be started yet: "
            f"{reason}. Run the phase on another provider."
        )


def require_offered_providers(phases: Iterable[PhaseDefinition | ExecutablePhase]) -> None:
    """Raise ``ProviderNotOfferedError`` if a phase, or its fallback, names one behind the gate."""
    for phase in phases:
        for provider in _named_providers(phase):
            for closed, reason in NOT_OFFERED_YET.items():
                if provider == closed:
                    raise ProviderNotOfferedError(closed, reason, phase_id=phase.phase_id)


def _named_providers(phase: PhaseDefinition | ExecutablePhase) -> tuple[str | None, ...]:
    own = phase.agent_config.provider if isinstance(phase, ExecutablePhase) else phase.provider
    fallback = phase.fallback_agent.provider if phase.fallback_agent is not None else None
    return own, fallback
