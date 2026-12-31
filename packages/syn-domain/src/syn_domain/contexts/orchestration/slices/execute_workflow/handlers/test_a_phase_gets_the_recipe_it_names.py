"""The recipe that a phase names reaches its agent, and ends before its workspace (ADR-082)."""

from __future__ import annotations

import importlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError

from syn_domain.contexts._shared.repository_ref import RepositoryRef
from syn_domain.contexts.orchestration._shared.TodoValueObjects import TodoAction, TodoItem
from syn_domain.contexts.orchestration._shared.workflow_definition import WorkflowDefinition
from syn_domain.contexts.orchestration._shared.yaml_to_command import (
    build_command_from_definition,
)
from syn_domain.contexts.orchestration.domain.aggregate_workflow_template.WorkflowTemplateAggregate import (
    WorkflowTemplateAggregate,
)
from syn_domain.contexts.orchestration.domain.commands.ExecuteWorkflowCommand import (
    ExecuteWorkflowCommand,
)
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    AppliedHooks,
    RecipeRequest,
    RecipeUnavailableError,
    ServedRecipe,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ExecuteWorkflowHandler import (
    ExecuteWorkflowHandler,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.processor_types import (
    WorkflowExecutionResult,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
        ExecutablePhase,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeToolsPort
    from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.WorkspaceProvisionHandler import (
        ProvisionResult,
    )

pytestmark = pytest.mark.unit

URL = "https://github.com/octo/repo"

# The package exports the class under the module's own name.
module = importlib.import_module(
    "syn_domain.contexts.orchestration.slices.execute_workflow.handlers.WorkspaceProvisionHandler"
)


def _yaml(*lines: str) -> str:
    extra = "".join(f"    {line}\n" for line in lines)
    return f"""
id: wf-recipe
name: Recipe
type: custom
classification: standard
phases:
  - id: implement
    name: Implement
    order: 1
    prompt_template: "the task"
{extra}"""


class _Known:
    """Says that it has every recipe but one."""

    async def require(self, recipe: str, provider: str) -> None:
        if recipe == "lost":
            msg = f"{recipe} for {provider} is not here"
            raise RecipeUnavailableError(msg)


async def _phase(*lines: str, tools: object = _Known(), repos: int = 1) -> ExecutablePhase:
    """The phase production would run, after the template's event round trip."""
    origin = WorkflowTemplateAggregate()
    origin.create_workflow(
        build_command_from_definition(WorkflowDefinition.from_yaml(_yaml(*lines)))
    )
    (envelope,) = origin.get_uncommitted_events()
    created = envelope.event
    stored = WorkflowTemplateAggregate()
    stored.apply_event(type(created).model_validate(created.model_dump(mode="json")))
    phases: list[ExecutablePhase] = []

    async def run(**said: object) -> WorkflowExecutionResult:
        phases.extend(cast("list[ExecutablePhase]", said["phases"]))
        return WorkflowExecutionResult(
            workflow_id="wf-recipe",
            execution_id="e",
            status="completed",
            started_at=datetime.now(UTC),
        )

    handler = ExecuteWorkflowHandler(
        processor=MagicMock(run=run),
        workflow_repository=MagicMock(get_by_id=AsyncMock(return_value=stored)),
        recipe_tools=cast("RecipeToolsPort | None", tools),
    )
    given = [RepositoryRef.parse(f"{URL}-{n}" if n else URL) for n in range(repos)]
    try:
        await handler.handle(ExecuteWorkflowCommand(aggregate_id="wf-recipe", repos=given))
    except RecipeUnavailableError:
        assert not phases
        raise
    return phases[0]


async def test_nothing_starts_if_the_definition_that_starts_cannot_have_its_recipe() -> None:
    """Whoever accepted the start may have read an older definition, or none."""
    with pytest.raises(RecipeUnavailableError, match="lost for claude is not here"):
        await _phase("recipe: lost")
    with pytest.raises(RecipeUnavailableError, match="has no recipes"):
        await _phase("recipe: build-it", tools=None)
    with pytest.raises(RecipeUnavailableError, match="exactly one repository, and has 2"):
        await _phase("recipe: build-it", repos=2)
    assert (await _phase(tools=None, repos=2)).recipe is None


HOOKS = AppliedHooks("build-it", "2.1.358", "d" * 64, ("guard", "finish"), ("finish",))


class _Tools(_Known):
    hooks: AppliedHooks | None = None

    def __init__(self, happened: list[str]) -> None:
        self.happened, self.asked = happened, list[RecipeRequest]()

    @asynccontextmanager
    async def serve(self, request: RecipeRequest, workspace: object) -> AsyncIterator[ServedRecipe]:
        del workspace
        self.asked.append(request)
        self.happened.append("tools opened")
        try:
            yield ServedRecipe(
                "Use `tool`.\n", "/usr/bin:/workspace/.tools", ("--settings", "f"), self.hooks
            )
        finally:
            self.happened.append("tools closed")


@pytest.fixture
def happened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The order of what matters here. Everything else about provisioning has its own tests."""
    order: list[str] = []
    handler = module.WorkspaceProvisionHandler
    for step in ("_hydrate_workspace", "_prepare_for_agent", "_inject_phase_artifacts"):
        monkeypatch.setattr(handler, step, AsyncMock(side_effect=lambda *_, **__: None))
    monkeypatch.setattr(module, "verify_provisioned_checkout", AsyncMock(return_value=()))

    async def launch(
        _self: object, _phase: object, prompt: str, *_: object
    ) -> tuple[list[str], dict[str, str]]:
        return [prompt], {"SESSION": "s"}

    monkeypatch.setattr(handler, "_launch_for", launch)
    return order


async def _provision(
    phase: ExecutablePhase,
    happened: list[str],
    tools: _Tools | None,
    repos: tuple[str, ...] = (URL,),
) -> ProvisionResult:
    @asynccontextmanager
    async def workspace() -> AsyncIterator[MagicMock]:
        happened.append("workspace opened")
        try:
            yield MagicMock(workspace_id="w", image_manifest=None)
        finally:
            happened.append("workspace closed")

    def create_workspace(*, recipe_hooks: bool, **_: object) -> object:
        assert recipe_hooks is (phase.recipe is not None)
        return workspace()

    async def prompt(*_: object) -> str:
        return "the task"

    handler = module.WorkspaceProvisionHandler(
        workspace_service=MagicMock(create_workspace=create_workspace),
        prompt_builder=prompt,
        command_builder=MagicMock(),
        recipe_tools=tools,
    )
    todo = TodoItem(execution_id="e", action=TodoAction.PROVISION_WORKSPACE, phase_id="implement")
    return await handler.handle(todo, phase, "wf-recipe", "s", repos=[*repos])


async def test_the_agent_gets_the_instructions_and_the_tools(happened: list[str]) -> None:
    tools = _Tools(happened)
    result = await _provision(await _phase("recipe: build-it"), happened, tools)
    assert tools.asked == [RecipeRequest("build-it", "implement", "claude", URL)]
    prompt, *arguments = result.claude_cmd
    assert arguments == ["--settings", "f"]
    assert prompt.startswith("Use `tool`.\n")
    assert prompt.endswith("\n\nthe task")
    assert result.agent_env == {"SESSION": "s", "PATH": "/usr/bin:/workspace/.tools"}
    assert happened == ["workspace opened", "tools opened"]
    await result.workspace_cm.__aexit__(None, None, None)
    assert happened[2:] == ["tools closed", "workspace closed"]


async def test_the_phase_says_which_exit_gates_nobody_runs(
    happened: list[str], caplog: pytest.LogCaptureFixture
) -> None:
    tools = _Tools(happened)
    tools.hooks = HOOKS
    lines = ("recipe: build-it", "agent: {provider: claude, allow_delegation: true}")
    result = await _provision(await _phase(*lines), happened, tools)
    assert result.served is not None
    assert result.served.recipe.hooks == HOOKS
    assert tools.asked[0].may_delegate
    assert "its exit gates are not run: finish" in caplog.text


async def test_a_phase_without_a_recipe_is_as_it_was(happened: list[str]) -> None:
    tools = _Tools(happened)
    result = await _provision(await _phase(), happened, tools)
    assert (result.claude_cmd, result.agent_env) == (["the task"], {"SESSION": "s"})
    assert result.served is None
    await result.workspace_cm.__aexit__(None, None, None)
    assert happened == ["workspace opened", "workspace closed"]


async def test_what_fails_after_the_tools_closes_them_too(
    happened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        module.WorkspaceProvisionHandler, "_launch_for", AsyncMock(side_effect=OSError("no"))
    )
    with pytest.raises(OSError, match="no"):
        await _provision(await _phase("recipe: build-it"), happened, _Tools(happened))
    assert happened == ["workspace opened", "tools opened", "tools closed", "workspace closed"]


async def test_no_agent_starts_without_the_recipe_it_was_promised(happened: list[str]) -> None:
    phase = await _phase("recipe: build-it")
    with pytest.raises(RecipeUnavailableError, match="has no recipes"):
        await _provision(phase, happened, None)
    for repos in ((), (URL, f"{URL}-2")):
        with pytest.raises(RecipeUnavailableError, match="exactly one repository"):
            await _provision(phase, happened, _Tools(happened), repos)
    assert happened == ["workspace opened", "workspace closed"] * 3


@pytest.mark.parametrize(
    ("lines", "says"),
    [
        (("recipe: ../elsewhere",), "pattern"),
        (("recipe: build-it", "clone_repos: false"), "clone_repos"),
        (("recipe: build-it", "fallback_agent: {provider: codex}"), "fallback_agent"),
    ],
)
def test_the_yaml_refuses_what_cannot_work(lines: tuple[str, ...], says: str) -> None:
    with pytest.raises(ValidationError, match=says):
        WorkflowDefinition.from_yaml(_yaml(*lines))
