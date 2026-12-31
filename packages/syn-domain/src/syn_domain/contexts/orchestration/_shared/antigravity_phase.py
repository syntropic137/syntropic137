"""What a phase that may run on ``antigravity`` must not declare.

Separate from the gate (``offered_providers``): these hold when it is open too.
A phase on other providers passes untouched.
"""

from __future__ import annotations

from syn_shared.agents import AgentProvider, require_phase_model
from syn_shared.delegation import require_delegation_support


class UnsupportedOnAntigravityError(ValueError):
    """A phase that may run on antigravity declares something it cannot have there."""


def require_unmixed_antigravity(
    provider: str | None, fallback: str | None, *, phase_id: str | None
) -> None:
    """Refuse antigravity as the primary or the fallback of another provider.

    Both agents of a phase run in one workspace as one user. A codex login is a
    file there. A claude token is in the environment of the claude process and
    of every process it leaves behind, which the other agent can read in /proc.
    """
    if fallback is None:
        return
    agents = {provider or AgentProvider.CLAUDE, fallback}
    if AgentProvider.ANTIGRAVITY in agents and len(agents) > 1:
        other = next(a for a in agents if a != AgentProvider.ANTIGRAVITY)
        raise UnsupportedOnAntigravityError(
            f"Phase {phase_id!r} combines 'antigravity' with '{other}' as agent and "
            f"fallback_agent. They would share one workspace, where antigravity could read "
            f"the {other} credential. Use antigravity for both, or for neither."
        )


def require_antigravity_can_honour(phase: object) -> None:
    """Raise if ``phase`` may run on antigravity and declares what that cannot do.

    The one check for an install, a phase edit, a start and a pinned phase, none
    of which passes the YAML validators. A pinned phase carries its declarations
    in ``agent_config``, a stored one on itself.
    """
    phase_id: str | None = getattr(phase, "phase_id", None)
    own = getattr(phase, "agent_config", phase)
    provider: str | None = getattr(own, "provider", None)
    fallback = getattr(phase, "fallback_agent", None)
    require_unmixed_antigravity(
        provider, fallback.provider if fallback is not None else None, phase_id=phase_id
    )
    if provider != AgentProvider.ANTIGRAVITY:
        return
    for agent in (own, fallback):
        if agent is not None:
            _require_agent_can_honour(agent, phase_id)


def _require_agent_can_honour(agent: object, phase_id: str | None) -> None:
    if tools := getattr(agent, "allowed_tools", ()):
        raise UnsupportedOnAntigravityError(
            f"Phase {phase_id!r}: provider 'antigravity' cannot honour allowed_tools "
            f"({', '.join(map(str, tools))}). Its CLI takes no tool list, so one would be "
            "accepted and never applied. Remove allowed_tools, or run this phase on 'claude'."
        )
    provider = AgentProvider.ANTIGRAVITY
    if getattr(agent, "allow_delegation", False) or getattr(agent, "require_delegation", False):
        require_delegation_support(provider, phase_id=phase_id)
    require_phase_model(provider, getattr(agent, "model", None), phase_id=phase_id)
