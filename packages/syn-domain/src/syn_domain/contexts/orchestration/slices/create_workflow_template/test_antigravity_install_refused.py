"""An install refuses an antigravity phase that declares what its CLI cannot honour.

The command is built by hand, as a direct caller would: the YAML and the API
validators, which refuse the same, never see it.
"""

from __future__ import annotations

import pytest

from syn_domain.contexts.orchestration._shared.antigravity_phase import (
    UnsupportedOnAntigravityError,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    FallbackAgent,
    PhaseDefinition,
)
from syn_domain.contexts.orchestration.slices.create_workflow_template.test_create_workflow_template import (
    InMemoryWorkflowRepository,
)
from syn_domain.contexts.orchestration.slices.create_workflow_template.test_retired_fallback_model_refused import (
    _command,
    _handler,
)
from syn_shared.agents import ANTIGRAVITY_MODEL_SLUGS, AgentProvider
from syn_shared.delegation import DelegationNotSupportedError

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_PHASE = PhaseDefinition(
    phase_id="p",
    name="P",
    order=1,
    prompt_template="Probe",
    provider=AgentProvider.ANTIGRAVITY,
    model=next(iter(ANTIGRAVITY_MODEL_SLUGS)),
)


async def _install(phase: PhaseDefinition) -> InMemoryWorkflowRepository:
    repository = InMemoryWorkflowRepository()
    command = _command("{provider: claude, model: sonnet}").model_copy(update={"phases": [phase]})
    try:
        await _handler(repository).handle(command)
    except ValueError:
        assert repository.streams == {}
        raise
    return repository


@pytest.mark.parametrize(
    ("phase", "error"),
    [
        (_PHASE.model_copy(update={"allowed_tools": ["Read"]}), UnsupportedOnAntigravityError),
        (_PHASE.model_copy(update={"allow_delegation": True}), DelegationNotSupportedError),
        (
            _PHASE.model_copy(update={"fallback_agent": FallbackAgent(provider="codex")}),
            UnsupportedOnAntigravityError,
        ),
    ],
    ids=["tool-list", "delegation", "codex-fallback"],
)
async def test_it_is_refused_before_saving(phase: PhaseDefinition, error: type[Exception]) -> None:
    with pytest.raises(error):
        await _install(phase)


async def test_one_that_declares_none_of_it_is_installed() -> None:
    assert "wf" in (await _install(_PHASE)).streams
