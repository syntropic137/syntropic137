"""A workflow file may name `antigravity`; what that provider cannot honour is refused in it."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from syn_domain.contexts.orchestration._shared.workflow_definition import PhaseYamlDefinition
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    PhaseDefinition,
)
from syn_shared.agents import ANTIGRAVITY_MODEL_SLUGS, AgentProvider, ModelAlias

pytestmark = pytest.mark.unit

_SLUG = next(iter(ANTIGRAVITY_MODEL_SLUGS))
_AGY = {"provider": "antigravity", "model": _SLUG}
_CLAUDE = {"provider": "claude", "model": ModelAlias.OPUS.value}


def _phase(**extra: object) -> PhaseYamlDefinition:
    return PhaseYamlDefinition.model_validate(
        {"id": "review", "name": "Review", "order": 1, "prompt_template": "x", **extra}
    )


def test_it_is_stored_and_read_back_as_itself() -> None:
    stored = _phase(agent=_AGY, max_cost_usd=5).to_domain()

    replayed = PhaseDefinition.model_validate(stored.model_dump())

    assert (replayed.provider, replayed.model) == (AgentProvider.ANTIGRAVITY, _SLUG)


@pytest.mark.parametrize(
    ("tools", "allow", "require", "why"),
    [
        (["Read"], False, False, "allowed_tools"),
        ([], True, False, "Delegation works between"),
        ([], True, True, "Delegation works between"),
    ],
)
def test_what_it_cannot_honour_is_refused(
    tools: list[str], allow: bool, require: bool, why: str
) -> None:
    agent = {**_AGY, "allow_delegation": allow, "require_delegation": require}
    with pytest.raises(ValidationError, match=why) as refused:
        _phase(agent=agent, allowed_tools=tools)
    assert "antigravity" in str(refused.value)


@pytest.mark.parametrize("other", ["codex", "claude"])
def test_it_is_not_combined_with_another_provider(other: str) -> None:
    for agent, fallback in ((_AGY, {"provider": other}), ({"provider": other}, _AGY)):
        with pytest.raises(ValidationError, match=f"could read the {other} credential"):
            _phase(agent=agent, fallback_agent=fallback)
    with pytest.raises(ValidationError, match="could read the claude credential"):
        _phase(fallback_agent=_AGY)
    _phase(agent=_AGY, fallback_agent=_AGY)


@pytest.mark.parametrize("model", [None, ModelAlias.OPUS.value])
def test_it_must_name_a_model_of_its_own(model: str | None) -> None:
    agent = {"provider": "antigravity", **({"model": model} if model else {})}
    with pytest.raises(ValidationError, match="has no default model"):
        _phase(agent=agent)


def test_an_unresolved_prompt_file_may_still_bring_the_model() -> None:
    phase = PhaseYamlDefinition.model_validate(
        {
            "id": "review",
            "name": "Review",
            "order": 1,
            "prompt_file": "phases/review.md",
            "agent": {"provider": "antigravity"},
        }
    )
    assert phase.agent is not None
    assert phase.agent.model is None
