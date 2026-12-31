"""An `antigravity` phase from the execution handler to the end of its stream.

The gate is closed (``NOT_OFFERED_YET``), so nothing reaches the later parts in
production yet. They are tested here so that opening it connects tested code.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from syn_domain.contexts.orchestration import AgentLaunch
from syn_domain.contexts.orchestration._shared.offered_providers import (
    NOT_OFFERED_YET,
    ProviderNotOfferedError,
    require_offered_providers,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    AgentConfiguration,
    ExecutablePhase,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    PhaseDefinition,
)
from syn_domain.contexts.orchestration.domain.commands.ExecuteWorkflowCommand import (
    ExecuteWorkflowCommand,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.errors import (
    UnsupportedToolPolicyForProviderError,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ExecuteWorkflowHandler import (
    _build_agent_config_from_phase,
    validate_phase_declarations,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers import (
    test_1376_the_handler_hands_the_limit_to_the_stream as streams,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.test_handlers import (
    _CODEX_GLOBAL,
    _REPO_AGENTS,
    _provisioned_files,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.WorkspaceProvisionHandler import (
    WorkspaceProvisionHandler,
    _agent_staging,
    _auth_staging_for,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_cost_limit import (
    PhaseCostLimit,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_removed_provider_execution import (
    WORKFLOW_ID,
    _make_handler,
    _rehydrate,
)
from syn_shared.agents import (
    ANTIGRAVITY_MODEL_SLUGS,
    AgentProvider,
    AgentRunner,
    PhaseModelRequiredError,
)
from syn_shared.delegation import DelegationNotSupportedError
from syn_shared.env_constants import (
    ENV_ANTHROPIC_API_KEY,
    ENV_CLAUDE_CODE_OAUTH_TOKEN,
    ENV_CODEX_AUTH_JSON,
    ENV_OPENAI_API_KEY,
)
from syn_shared.settings import reset_settings

if TYPE_CHECKING:
    from collections.abc import Iterator

    from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.WorkflowTemplateAggregate import (
        WorkflowTemplateAggregate,
    )

pytestmark = [pytest.mark.unit, pytest.mark.anyio]

_AGY = AgentProvider.ANTIGRAVITY
_SLUG = next(iter(ANTIGRAVITY_MODEL_SLUGS))
_FIXTURES = Path(__file__).resolve().parents[6] / "tests" / "fixtures" / "antigravity"


def _stored(**extra: object) -> PhaseDefinition:
    return PhaseDefinition.model_validate(
        {
            "phase_id": "review",
            "name": "Review",
            "order": 1,
            "prompt_template": "x",
            "provider": _AGY,
            "model": _SLUG,
            **extra,
        }
    )


def _workflow_of(phase: PhaseDefinition) -> WorkflowTemplateAggregate:
    workflow = _rehydrate()
    workflow._phases = [phase]
    return workflow


def _executable(provider: str = _AGY, model: str | None = _SLUG) -> ExecutablePhase:
    return ExecutablePhase(
        phase_id="review",
        name="Review",
        order=1,
        prompt_template="review it",
        agent_config=AgentConfiguration(provider=provider, model=model),
    )


# -- the gate -----------------------------------------------------------------


@pytest.mark.parametrize(
    "phase",
    [
        pytest.param(_stored(), id="stored"),
        pytest.param(_executable(), id="pinned"),
        pytest.param(
            _stored(
                provider="claude", model=None, fallback_agent={"provider": _AGY, "model": _SLUG}
            ),
            id="fallback",
        ),
    ],
)
def test_the_gate_refuses_with_the_phase_and_the_reason(
    phase: PhaseDefinition | ExecutablePhase, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ProviderNotOfferedError) as refused:
        require_offered_providers([phase])
    for part in ("'review'", "'antigravity'", NOT_OFFERED_YET[_AGY]):
        assert part in str(refused.value)

    monkeypatch.delitem(NOT_OFFERED_YET, _AGY)
    require_offered_providers([phase])


def test_the_gate_lets_the_other_providers_through() -> None:
    require_offered_providers([_executable("claude", None), _executable("codex", None)])
    require_offered_providers([_stored(provider=None, model=None)])


async def test_the_execution_handler_refuses_before_a_run_exists() -> None:
    handler, spies = _make_handler(_rehydrate(_AGY))

    with pytest.raises(ProviderNotOfferedError):
        await handler.handle(ExecuteWorkflowCommand(aggregate_id=WORKFLOW_ID))

    assert spies.execution_repository.mock_calls == []
    spies.workspace_service.create_workspace.assert_not_called()


# -- what a stored phase may not declare --------------------------------------

_TOOLS = UnsupportedToolPolicyForProviderError
_DELEGATION = DelegationNotSupportedError
_MODEL = PhaseModelRequiredError


@pytest.mark.parametrize(
    ("phase", "error"),
    [
        pytest.param(_stored(allowed_tools=("Read",)), _TOOLS, id="tool-list"),
        pytest.param(_stored(allow_delegation=True), _DELEGATION, id="allow-delegation"),
        pytest.param(_stored(require_delegation=True), _DELEGATION, id="require-delegation"),
        pytest.param(_stored(model=None), _MODEL, id="no-model"),
    ],
)
def test_a_stored_phase_it_cannot_honour_is_refused(
    phase: PhaseDefinition, error: type[Exception]
) -> None:
    with pytest.raises(error, match="review"):
        validate_phase_declarations(_workflow_of(phase))
    with pytest.raises(error, match="review"):
        _build_agent_config_from_phase(phase)


def _with_fallback(model: str | None = _SLUG, **declared: object) -> PhaseDefinition:
    fallback = {"provider": _AGY, "model": model}
    return _stored(provider="claude", model=None, fallback_agent=fallback, **declared)


@pytest.mark.parametrize(
    ("phase", "error"),
    [
        pytest.param(_with_fallback(allowed_tools=("Read",)), _TOOLS, id="tool-list"),
        pytest.param(_with_fallback(allow_delegation=True), _DELEGATION, id="allow-delegation"),
        pytest.param(_with_fallback(require_delegation=True), _DELEGATION, id="require-delegation"),
        pytest.param(_with_fallback(model=None), _MODEL, id="no-model"),
    ],
)
def test_so_is_a_stored_fallback(phase: PhaseDefinition, error: type[Exception]) -> None:
    with pytest.raises(error, match="review"):
        validate_phase_declarations(_workflow_of(phase))


# -- the workspace ------------------------------------------------------------


@pytest.fixture
def every_credential(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    fakes = {
        ENV_ANTHROPIC_API_KEY: "sk-ant-FAKE0000",
        ENV_CLAUDE_CODE_OAUTH_TOKEN: "FAKEoauth0000",
        ENV_OPENAI_API_KEY: "sk-proj-FAKE0000",
        ENV_CODEX_AUTH_JSON: '{"tokens":{"access_token":"FAKEaccess0000"}}',
    }
    for name, value in fakes.items():
        monkeypatch.setenv(name, value)
    reset_settings()
    yield [*fakes, *fakes.values()]
    reset_settings()


async def test_the_agent_gets_no_claude_or_codex_credential(every_credential: list[str]) -> None:
    assert _auth_staging_for(_AGY, False) == (False, False)
    assert _agent_staging(_executable()) == (False, frozenset({_AGY}))

    workspace = MagicMock()
    workspace.proxy_url = "http://envoy:10000"
    workspace.workspace_id = "ws-agy"
    workspace.inject_files = AsyncMock()
    handler = WorkspaceProvisionHandler(
        workspace_service=MagicMock(),
        prompt_builder=AsyncMock(return_value="review it"),
        command_builder=lambda _phase, _prompt: AgentLaunch(("agy",)),
    )
    command, env = await handler._launch_for(_executable(), "review it", workspace, "sess-agy", [])

    launched = " ".join([*command, *env.keys(), *env.values()])
    assert [c for c in every_credential if c in launched] == []


async def test_it_gets_the_instructions_themselves_not_an_import() -> None:
    files = await _provisioned_files(
        {_REPO_AGENTS: "RULE_7c1d\n"}, agent=AgentConfiguration(provider=_AGY, model=_SLUG)
    )
    assert "RULE_7c1d" in files["AGENTS.md"]
    assert "RULE_7c1d" not in files["CLAUDE.md"]
    assert _CODEX_GLOBAL not in files


async def test_beside_codex_each_gets_them_where_it_can_read_them() -> None:
    files = await _provisioned_files(
        {_REPO_AGENTS: "RULE_7c1d\n"},
        agent=AgentConfiguration(provider=AgentProvider.CODEX),
        fallback=AgentConfiguration(provider=_AGY, model=_SLUG),
    )
    assert "RULE_7c1d" in files["AGENTS.md"]
    assert "RULE_7c1d" in files[_CODEX_GLOBAL]


# -- the stream ---------------------------------------------------------------


def _recorded(name: str) -> list[str]:
    return (_FIXTURES / f"{name}.ndjson").read_text().splitlines()


async def test_its_own_processor_reads_its_stream() -> None:
    result, workspace = await streams._run(
        AgentRunner.ANTIGRAVITY, _recorded("tools_and_failures"), _SLUG, None
    )
    assert result.exit_code == 0
    assert not workspace.interrupted


async def test_a_failed_result_fails_the_phase_whatever_the_process_exits_with() -> None:
    """The scripted process exits 0; what ``agy`` exits with here is not measured."""
    result, _ = await streams._run(AgentRunner.ANTIGRAVITY, _recorded("not_logged_in"), _SLUG, None)
    assert result.exit_code == 1


async def test_a_cost_limit_stops_it() -> None:
    _, workspace = await streams._run(
        AgentRunner.ANTIGRAVITY,
        _recorded("tools_and_failures"),
        _SLUG,
        PhaseCostLimit(0.000001),
    )
    assert workspace.interrupted
