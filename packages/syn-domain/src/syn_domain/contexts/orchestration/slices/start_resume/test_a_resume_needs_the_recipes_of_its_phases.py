"""A resume is refused before it starts if a phase that it runs cannot have its recipe (ADR-082).

Otherwise the phases before that one run again, and are paid for, until its workspace says so.
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, cast

import pytest

from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeUnavailableError
from syn_domain.contexts.orchestration.slices.start_resume import StartResumeHandler
from syn_domain.contexts.orchestration.slices.start_resume import test_start_resume as resumes
from syn_domain.testing.fake_agent_handler import FakeAgentExecutionHandler

if TYPE_CHECKING:
    from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
        ExecutablePhase,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeToolsPort

pytestmark = pytest.mark.unit


class _Tools:
    def __init__(self) -> None:
        self.asked: list[tuple[str, str]] = []

    async def require(self, recipe: str, provider: str) -> None:
        self.asked.append((recipe, provider))


async def _handler(
    monkeypatch: pytest.MonkeyPatch, with_recipe: str | None, tools: object
) -> tuple[StartResumeHandler, resumes._Executions]:
    pinned = resumes._pinned

    def phases() -> list[ExecutablePhase]:
        return [replace(p, recipe="build-it") if p.name == with_recipe else p for p in pinned()]

    monkeypatch.setattr(resumes, "_pinned", phases)
    executions = resumes._Executions()
    await resumes._resumed(executions)
    processor = resumes._processor(
        executions,
        FakeAgentExecutionHandler.scripted(),
        resumes._Provisioned(),
        resumes._ArtifactQuery(),
    )
    known = cast("RecipeToolsPort | None", tools)
    return StartResumeHandler(processor, executions, recipe_tools=known), executions


@pytest.mark.parametrize("tools", [None, _Tools()])
async def test_a_resume_that_could_not_have_a_recipe_is_refused_before_it_starts(
    monkeypatch: pytest.MonkeyPatch, tools: object
) -> None:
    # `implement` comes after `plan`, where the resume starts. The parent has no repository.
    handler, executions = await _handler(monkeypatch, "Implement", tools)
    why = "has no recipes" if tools is None else "exactly one repository, and has 0"
    for start in (handler.validate, handler.handle):
        with pytest.raises(RecipeUnavailableError, match=why):
            await start(resumes.PARENT)
    assert resumes.RESUME not in executions.streams


async def test_a_resume_without_a_recipe_asks_for_none(monkeypatch: pytest.MonkeyPatch) -> None:
    handler, _ = await _handler(monkeypatch, None, None)
    assert (await handler.validate(resumes.PARENT)).execution_id == resumes.RESUME
