"""An `antigravity` phase from the execution handler to the end of its stream.

The gate is closed (``NOT_OFFERED_YET``), so nothing reaches the later parts in
production yet. They are tested here so that opening it connects tested code.
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from syn_domain.contexts.orchestration import AgentLaunch
from syn_domain.contexts.orchestration._shared.antigravity_phase import (
    UnsupportedOnAntigravityError,
)
from syn_domain.contexts.orchestration._shared.offered_providers import (
    NOT_OFFERED_YET,
    ProviderNotOfferedError,
    require_offered_providers,
)
from syn_domain.contexts.orchestration._shared.TodoValueObjects import TodoAction, TodoItem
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
    _fallback_agent_config,
    validate_phase_declarations,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers import (
    test_1376_the_handler_hands_the_limit_to_the_stream as streams,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.AgentExecutionHandler import (
    AgentExecutionHandler,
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
from syn_domain.contexts.orchestration.slices.start_resume import test_start_resume as resumes
from syn_domain.testing.fake_agent_handler import FakeAgentExecutionHandler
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


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(NOT_OFFERED_YET, _AGY)


# -- the gate -----------------------------------------------------------------


@pytest.mark.parametrize(
    "phase",
    [
        pytest.param(_stored(), id="stored"),
        pytest.param(_executable(), id="pinned"),
        pytest.param(
            _stored(fallback_agent={"provider": _AGY, "model": _SLUG}, provider="claude"),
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


async def test_the_processor_refuses_before_a_run_is_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executions = resumes._Executions()
    processor = resumes._processor(
        executions, FakeAgentExecutionHandler.scripted(), resumes._Provisioned()
    )
    with pytest.raises(ProviderNotOfferedError):
        await processor.run("wf", "Direct", [_executable()], {}, "exec-direct")
    assert executions.streams == {}

    # A resume that reaches the processor with a pinned antigravity phase.
    pinned = [*resumes._pinned()[:2], replace(_executable(), phase_id="implement", order=3)]
    with monkeypatch.context() as opened:
        opened.delitem(NOT_OFFERED_YET, _AGY)
        opened.setattr(resumes, "_pinned", lambda: pinned)
        parent = await resumes._resumed(executions)
    command = parent.resume_start_command()
    with pytest.raises(ProviderNotOfferedError):
        await processor.run_resume(command)
    assert resumes.RESUME not in executions.streams


async def _provision(phase: ExecutablePhase) -> MagicMock:
    service = MagicMock()
    handler = WorkspaceProvisionHandler(service, AsyncMock(), MagicMock())
    todo = TodoItem(
        execution_id="e", action=TodoAction.PROVISION_WORKSPACE, phase_id=phase.phase_id
    )
    try:
        await handler.handle(todo, phase, "wf", "sess")
    finally:
        service.create_workspace.assert_not_called()
    return service


async def test_provisioning_refuses_before_a_workspace_exists() -> None:
    with pytest.raises(ProviderNotOfferedError):
        await _provision(_executable())


# -- one workspace never holds antigravity and another agent ------------------


@pytest.mark.parametrize("other", [AgentProvider.CODEX, AgentProvider.CLAUDE])
@pytest.mark.parametrize("antigravity_first", [True, False])
@pytest.mark.usefixtures("gate_open")
async def test_antigravity_is_never_mixed_even_with_the_gate_open(
    other: AgentProvider, antigravity_first: bool
) -> None:
    """Refused at a start and again before a credential is staged."""
    agy = {"provider": _AGY, "model": _SLUG}
    if antigravity_first:
        stored = _stored(fallback_agent={"provider": other})
        first, second = _executable(), _executable(other, None)
    else:
        stored = _stored(provider=other, model=None, fallback_agent=agy)
        first, second = _executable(other, None), _executable()
    with pytest.raises(UnsupportedOnAntigravityError, match=f"{other} credential"):
        validate_phase_declarations(_workflow_of(stored))
    with pytest.raises(UnsupportedOnAntigravityError, match=f"{other} credential"):
        await _provision(replace(first, fallback_agent=second.agent_config))


# -- a phase built by a caller, which no validator has seen --------------------


def _pinned_with(declared: AgentConfiguration) -> ExecutablePhase:
    return replace(_executable(), agent_config=declared)


_OWN = AgentConfiguration(provider=_AGY, model=_SLUG)


@pytest.mark.parametrize(
    ("phase", "error"),
    [
        pytest.param(
            _pinned_with(replace(_OWN, allow_delegation=True)),
            DelegationNotSupportedError,
            id="delegation",
        ),
        pytest.param(
            _pinned_with(replace(_OWN, allowed_tools=("Read",))),
            UnsupportedOnAntigravityError,
            id="tool-list",
        ),
        pytest.param(
            _pinned_with(AgentConfiguration(provider=_AGY)), PhaseModelRequiredError, id="no-model"
        ),
        pytest.param(
            replace(_executable(), fallback_agent=replace(_OWN, allow_delegation=True)),
            DelegationNotSupportedError,
            id="fallback-delegation",
        ),
    ],
)
@pytest.mark.usefixtures("gate_open")
async def test_past_the_gate_a_pinned_phase_is_held_to_the_same_rules(
    phase: ExecutablePhase, error: type[Exception]
) -> None:
    """Delegation would stage the codex login and hand over the claude credential."""
    executions = resumes._Executions()
    processor = resumes._processor(
        executions, FakeAgentExecutionHandler.scripted(), resumes._Provisioned()
    )
    with pytest.raises(error):
        await processor.run("wf", "Direct", [phase], {}, "exec-direct")
    assert executions.streams == {}
    with pytest.raises(error):
        await _provision(phase)


# -- what a stored phase may not declare --------------------------------------

_TOOLS = UnsupportedOnAntigravityError
_DELEGATION = DelegationNotSupportedError
_MODEL = PhaseModelRequiredError


@pytest.mark.parametrize(
    ("phase", "error"),
    [
        pytest.param(_stored(allowed_tools=("Read",)), _TOOLS, id="tool-list"),
        pytest.param(_stored(allow_delegation=True), _DELEGATION, id="allow-delegation"),
        pytest.param(_stored(require_delegation=True), _DELEGATION, id="require-delegation"),
        pytest.param(_stored(model=None), _MODEL, id="no-model"),
        pytest.param(_stored(fallback_agent={"provider": _AGY}), _MODEL, id="fallback-no-model"),
    ],
)
def test_a_stored_phase_it_cannot_honour_is_refused(
    phase: PhaseDefinition, error: type[Exception]
) -> None:
    with pytest.raises(error, match="review"):
        validate_phase_declarations(_workflow_of(phase))
    with pytest.raises(error, match="review"):
        _build_agent_config_from_phase(phase)


def test_a_stored_claude_phase_with_a_codex_fallback_is_admitted_as_before() -> None:
    """Its tool list is refused where it always was: when the fallback is built."""
    phase = _stored(
        provider="claude",
        model=None,
        allowed_tools=("Read",),
        fallback_agent={"provider": "codex"},
    )
    validate_phase_declarations(_workflow_of(phase))
    with pytest.raises(UnsupportedToolPolicyForProviderError):
        _fallback_agent_config(phase, _build_agent_config_from_phase(phase))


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


@pytest.mark.parametrize(("provider", "staged"), [(_AGY, False), (AgentProvider.CODEX, True)])
@pytest.mark.usefixtures("gate_open")
async def test_provisioning_stages_the_codex_login_for_codex_alone(
    provider: str, staged: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    provisioning = sys.modules[WorkspaceProvisionHandler.__module__]
    secrets = AsyncMock(wraps=provisioning._setup_secrets)
    monkeypatch.setattr(provisioning, "_setup_secrets", secrets)
    model = _SLUG if provider == _AGY else None
    await _provisioned_files({}, agent=AgentConfiguration(provider=provider, model=model))
    assert [c.kwargs["include_codex_auth"] for c in secrets.await_args_list] == [staged]


@pytest.mark.usefixtures("gate_open")
async def test_it_gets_the_instructions_themselves_not_an_import() -> None:
    files = await _provisioned_files(
        {_REPO_AGENTS: "RULE_7c1d\n"}, agent=AgentConfiguration(provider=_AGY, model=_SLUG)
    )
    assert "RULE_7c1d" in files["AGENTS.md"]
    assert "RULE_7c1d" not in files["CLAUDE.md"]
    assert _CODEX_GLOBAL not in files


# -- the stream ---------------------------------------------------------------


def _recorded(name: str) -> list[str]:
    return (_FIXTURES / f"{name}.ndjson").read_text().splitlines()


@pytest.mark.parametrize(
    ("argv", "runner"),
    [
        (["agy"], AgentRunner.ANTIGRAVITY),
        (["agy"], AgentRunner.CLAUDE),
        (["sh", "-c", "script", "wrapper", "agy", "--model", _SLUG], AgentRunner.CLAUDE),
        (["claude"], AgentRunner.ANTIGRAVITY),
    ],
    ids=["both", "only-the-argv", "wrapped", "only-the-runner"],
)
async def test_behind_the_gate_no_agent_process_starts(
    argv: list[str], runner: AgentRunner
) -> None:
    workspace = MagicMock()
    with pytest.raises(ProviderNotOfferedError, match="review"):
        await AgentExecutionHandler(controller=None).handle(
            todo=TodoItem(execution_id="e", action=TodoAction.RUN_AGENT, phase_id="review"),
            workspace=workspace,
            agent_env={},
            claude_cmd=argv,
            session_id="sess",
            agent_model=_SLUG,
            timeout_seconds=60,
            collector=MagicMock(),
            runner=runner,
        )
    assert workspace.mock_calls == []


@pytest.mark.usefixtures("gate_open")
async def test_its_own_processor_reads_its_stream() -> None:
    result, workspace = await streams._run(
        AgentRunner.ANTIGRAVITY, _recorded("tools_and_failures"), _SLUG, None
    )
    assert result.exit_code == 0
    assert not workspace.interrupted


@pytest.mark.usefixtures("gate_open")
async def test_a_failed_result_fails_the_phase_whatever_the_process_exits_with() -> None:
    """The scripted process exits 0; what ``agy`` exits with here is not measured."""
    result, _ = await streams._run(AgentRunner.ANTIGRAVITY, _recorded("not_logged_in"), _SLUG, None)
    assert result.exit_code == 1


@pytest.mark.usefixtures("gate_open")
async def test_a_cost_limit_stops_it() -> None:
    _, workspace = await streams._run(
        AgentRunner.ANTIGRAVITY,
        _recorded("tools_and_failures"),
        _SLUG,
        PhaseCostLimit(0.000001),
    )
    assert workspace.interrupted
