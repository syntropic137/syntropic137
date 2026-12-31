"""What `antigravity` may and may not declare, as the shared rules see it."""

from __future__ import annotations

import pytest

from syn_shared.agents import (
    ANTIGRAVITY_MODEL_SLUGS,
    PROVIDERS_WITHOUT_TOOL_LIST,
    AgentProvider,
    AgentRunner,
    CodexModelAlias,
    ModelAlias,
    ModelId,
    PhaseModelDefaults,
    PhaseModelRequiredError,
    model_is_for_provider,
    normalize_phase_model,
    require_enforceable_cost_limit,
    require_executable_provider,
    require_phase_model,
    resolve_phase_model,
    runner_for_provider,
)
from syn_shared.delegation import DelegationNotSupportedError, require_delegation_support

pytestmark = pytest.mark.unit

_AGY = AgentProvider.ANTIGRAVITY
_SLUG = next(iter(ANTIGRAVITY_MODEL_SLUGS))


def test_it_has_its_own_runner_and_falls_through_to_no_other() -> None:
    assert require_executable_provider(_AGY) is _AGY
    assert runner_for_provider(_AGY) is AgentRunner.ANTIGRAVITY
    assert _AGY in PROVIDERS_WITHOUT_TOOL_LIST


@pytest.mark.parametrize("slug", ANTIGRAVITY_MODEL_SLUGS)
def test_a_model_slug_is_kept_on_antigravity_and_replaced_elsewhere(slug: str) -> None:
    assert normalize_phase_model(_AGY, slug, PhaseModelDefaults()) == (slug, False)
    assert model_is_for_provider(slug, AgentProvider.CLAUDE) is False
    assert model_is_for_provider(slug, AgentProvider.CODEX) is False


@pytest.mark.parametrize(
    "model", [None, "", ModelAlias.OPUS, CodexModelAlias.GPT_SOL, ModelId.GEMINI_4_NEON]
)
def test_without_a_usable_model_it_is_refused_not_given_another_providers(
    model: str | None,
) -> None:
    assert resolve_phase_model(_AGY, model) is None
    with pytest.raises(PhaseModelRequiredError, match=_SLUG):
        normalize_phase_model(_AGY, model, PhaseModelDefaults())
    with pytest.raises(PhaseModelRequiredError, match="'review'"):
        require_phase_model(_AGY, model, phase_id="review")


@pytest.mark.parametrize("provider", [None, AgentProvider.CLAUDE, AgentProvider.CODEX])
def test_the_other_providers_still_have_a_default(provider: str | None) -> None:
    require_phase_model(provider, None)


def test_a_cost_limit_can_stop_it() -> None:
    require_enforceable_cost_limit(_AGY, 5, phase_id="review")


def test_only_antigravity_cannot_delegate() -> None:
    for provider in (None, AgentProvider.CLAUDE, AgentProvider.CODEX):
        require_delegation_support(provider)
    with pytest.raises(DelegationNotSupportedError, match=r"'review'.*'antigravity'"):
        require_delegation_support(_AGY, phase_id="review")
