"""No run of a phase on `antigravity` begins: not by a start, a trigger or a resume.

The workflow itself may be stored and read. One gate refuses for all three
(``NOT_OFFERED_YET``), so tests here also open it and see that refusal go.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
import test_1003_a_trigger_with_an_unresolvable_skill_fails as triggers  # pyright: ignore[reportMissingImports]
from fastapi import HTTPException
from test_resume_endpoint import (  # pyright: ignore[reportMissingImports]
    PARENT,
    _Executions,
    _point_wiring_at,
)
from test_resume_refuses_a_request_above_todays_ceiling import (  # pyright: ignore[reportMissingImports]
    _parent,
)

from syn_api._wiring_admission import BackgroundWorkflowDispatcher
from syn_api.routes.executions import commands
from syn_api.routes.executions.resume import ResumeRequest, resume
from syn_api.routes.workflows.commands import _build_phase_defs
from syn_domain.contexts.orchestration import (
    ExecuteWorkflowHandler,
    ProviderNotOfferedError,
    UnsupportedOnAntigravityError,
)
from syn_domain.contexts.orchestration._shared.offered_providers import NOT_OFFERED_YET
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    AgentConfiguration,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.value_objects import (
    FallbackAgent,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_removed_provider_execution import (
    WORKFLOW_ID,
    _rehydrate,
    _WorkflowRepositoryStub,
)
from syn_domain.contexts.orchestration.slices.start_resume.StartResumeHandler import (
    StartResumeHandler,
)
from syn_shared.agents import ANTIGRAVITY_MODEL_SLUGS, AgentProvider
from syn_shared.delegation import DelegationNotSupportedError

if TYPE_CHECKING:
    from syn_domain.contexts.orchestration.domain.aggregate_execution.WorkflowExecutionAggregate import (
        WorkflowExecutionAggregate,
    )

pytestmark = pytest.mark.unit

_AGY = AgentProvider.ANTIGRAVITY
_SLUG = next(iter(ANTIGRAVITY_MODEL_SLUGS))
_WHY = NOT_OFFERED_YET[_AGY]


@pytest.fixture
def gate_open(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(NOT_OFFERED_YET, _AGY)


# -- start --------------------------------------------------------------------


async def _start(monkeypatch: pytest.MonkeyPatch) -> HTTPException:
    async def _connected() -> None:
        return None

    monkeypatch.setattr(commands, "ensure_connected", _connected)
    monkeypatch.setattr(
        commands, "get_workflow_repo", lambda: _WorkflowRepositoryStub(_rehydrate(_AGY))
    )
    with pytest.raises(HTTPException) as refused:
        await commands._validate_execution_request(WORKFLOW_ID, commands.ExecuteWorkflowRequest())
    return refused.value


async def test_a_start_is_a_422_that_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    refused = await _start(monkeypatch)
    assert refused.status_code == 422
    assert _WHY in str(refused.detail)


def test_a_mixed_phase_is_a_422_past_the_gate() -> None:
    workflow = _rehydrate("codex")
    fallback = FallbackAgent(provider=_AGY, model=_SLUG)
    workflow._phases = [p.model_copy(update={"fallback_agent": fallback}) for p in workflow.phases]
    with pytest.raises(HTTPException) as refused:
        commands._check_phase_declarations(workflow)
    assert refused.value.status_code == 422
    assert "codex credential" in str(refused.value.detail)


@pytest.mark.usefixtures("gate_open")
async def test_past_the_gate_a_start_still_needs_a_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """The stored template names none, and there is no default to give it."""
    refused = await _start(monkeypatch)
    assert refused.status_code == 422
    assert "has no default model" in str(refused.detail)


# -- trigger ------------------------------------------------------------------


@pytest.fixture
def on_antigravity(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stored phase that is valid but for the gate, behind the real declaration check."""
    workflow = _rehydrate(_AGY)
    workflow._phases = [p.model_copy(update={"model": _SLUG}) for p in workflow.phases]
    real = ExecuteWorkflowHandler.__new__(ExecuteWorkflowHandler)
    real._workflow_repo = triggers._Workflows(workflow)  # type: ignore[assignment]

    async def _validate(_self: object, workflow_id: str) -> None:
        await real.validate_stored_declarations(workflow_id)

    monkeypatch.setattr(triggers, "_Workflow", lambda _skill, _recipe: workflow)
    monkeypatch.setattr(triggers._Handler, "validate_stored_declarations", _validate)


@pytest.mark.usefixtures("on_antigravity")
async def test_a_trigger_records_why_and_starts_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, dispatcher, store, processed = await triggers._a_trigger_fires(
        monkeypatch, "registered"
    )
    try:
        status, reason = await triggers._status(store)
        assert status == "failed"
        assert _WHY in reason
        assert (handler.handled, processed) == (0, 0)
    finally:
        await dispatcher.shutdown()


async def test_a_stored_phase_without_a_model_is_refused_for_the_provider() -> None:
    """The refusal a trigger can record; a missing model alone it records as an exception."""
    handler = ExecuteWorkflowHandler.__new__(ExecuteWorkflowHandler)
    handler._workflow_repo = triggers._Workflows(_rehydrate(_AGY))  # type: ignore[assignment]
    with pytest.raises(ProviderNotOfferedError):
        await handler.validate_stored_declarations(WORKFLOW_ID)


@pytest.mark.usefixtures("on_antigravity", "gate_open")
async def test_past_the_gate_a_trigger_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, dispatcher, _, processed = await triggers._a_trigger_fires(monkeypatch, "registered")
    try:
        assert (handler.handled, processed) == (1, 1)
    finally:
        await dispatcher.shutdown()


async def test_a_recovered_request_is_refused_before_its_eval_is_resolved() -> None:
    """Resolving can freeze the eval, and this request was recorded without one."""
    workflow = _rehydrate(_AGY)
    workflow._phases = [p.model_copy(update={"model": _SLUG}) for p in workflow.phases]
    handler = ExecuteWorkflowHandler.__new__(ExecuteWorkflowHandler)
    handler._workflow_repo = triggers._Workflows(workflow)  # type: ignore[assignment]
    request = MagicMock(workflow_id=WORKFLOW_ID, withdrawn=False, launch_eval=None)
    budget = MagicMock()
    budget.position.return_value = None
    resolve_eval = AsyncMock()
    dispatcher = BackgroundWorkflowDispatcher(
        handler,
        budget=budget,
        requests=MagicMock(get_by_id=AsyncMock(return_value=request)),
        launch_eval_for_workflow=resolve_eval,
    )
    with pytest.raises(ProviderNotOfferedError):
        await dispatcher.start_requested("exec-1", on_failure=AsyncMock())
    resolve_eval.assert_not_called()


# -- resume -------------------------------------------------------------------


def _parent_with(phase_id: str) -> WorkflowExecutionAggregate:
    """Failed before `plan`, with one phase pinned on antigravity."""
    return _parent({}, agents={phase_id: AgentConfiguration(provider=_AGY, model=_SLUG)})


async def test_a_resume_is_a_422_and_the_parent_keeps_its_one_resume(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executions = _Executions(_parent_with("implement"))
    _point_wiring_at(executions, monkeypatch)

    with pytest.raises(HTTPException) as refused:
        await resume(PARENT, ResumeRequest())

    assert refused.value.status_code == 422
    assert _WHY in str(refused.value.detail)
    assert executions.saved == []


@pytest.mark.parametrize(
    ("pinned", "why"),
    [
        (AgentConfiguration(provider=_AGY, model=_SLUG, allow_delegation=True), "elegation"),
        (AgentConfiguration(provider=_AGY), "model"),
    ],
)
@pytest.mark.usefixtures("gate_open")
async def test_past_the_gate_a_resume_its_child_would_refuse_is_not_admitted(
    pinned: AgentConfiguration, why: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    executions = _Executions(_parent({}, agents={"implement": pinned}))
    _point_wiring_at(executions, monkeypatch)

    with pytest.raises(HTTPException) as refused:
        await resume(PARENT, ResumeRequest())

    assert refused.value.status_code == 422
    assert why in str(refused.value.detail)
    assert executions.saved == []


async def test_a_phase_the_resume_does_not_run_does_not_block_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executions = _Executions(_parent_with("research"))
    _point_wiring_at(executions, monkeypatch)

    assert (await resume(PARENT, ResumeRequest())).resume_phase_id == "plan"


async def test_a_resume_admitted_earlier_is_refused_when_it_would_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executions = _Executions(_parent_with("implement"))
    _point_wiring_at(executions, monkeypatch)
    with monkeypatch.context() as opened:
        opened.delitem(NOT_OFFERED_YET, _AGY)
        await resume(PARENT, ResumeRequest())
    assert executions.saved == [PARENT]

    processor = MagicMock()
    handler = StartResumeHandler(processor, executions)  # type: ignore[arg-type]
    for start in (handler.validate, handler.handle):
        with pytest.raises(ProviderNotOfferedError):
            await start(PARENT)
    assert processor.mock_calls == []


# -- the API's create path ----------------------------------------------------


def test_the_api_stores_such_a_phase_but_not_what_it_cannot_honour() -> None:
    phase = {
        "phase_id": "review",
        "name": "Review",
        "order": 1,
        "prompt_template": "x",
        "provider": "antigravity",
        "model": _SLUG,
    }
    (built,) = _build_phase_defs([phase])
    assert (built.provider, built.model) == (_AGY, _SLUG)
    for permission in ("allow_delegation", "require_delegation"):
        with pytest.raises(DelegationNotSupportedError, match="review"):
            _build_phase_defs([{**phase, "allow_delegation": True, permission: True}])
    with pytest.raises(UnsupportedOnAntigravityError, match="allowed_tools"):
        _build_phase_defs([{**phase, "allowed_tools": ["Read"]}])
    fallback = {"provider": "antigravity", "model": _SLUG}
    with pytest.raises(UnsupportedOnAntigravityError, match="fallback_agent"):
        _build_phase_defs([{**phase, "provider": "claude", "fallback_agent": fallback}])
    with pytest.raises(UnsupportedOnAntigravityError, match="allowed_tools"):
        _build_phase_defs([{**phase, "allowed_tools": ["Read"], "fallback_agent": fallback}])


def test_what_the_api_accepts_for_codex_is_unchanged() -> None:
    phase = {"phase_id": "p", "name": "P", "order": 1, "prompt_template": "x"}
    tools = {"allowed_tools": ["Read"]}
    _build_phase_defs([{**phase, **tools, "provider": "codex"}])
    _build_phase_defs([{**phase, **tools, "fallback_agent": {"provider": "codex"}}])
