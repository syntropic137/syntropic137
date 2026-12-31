"""A session says which hooks its agent runs under, and which exit gates nobody runs (ADR-081 D7)."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from syn_domain.contexts.agent_sessions import ObservationType
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import AppliedHooks, ServedRecipe
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_runtime import PhaseRuntime
from syn_domain.contexts.orchestration.slices.execute_workflow.recipe_launch import ServedLaunch
from syn_shared.events import RECIPE_HOOKS, VALID_EVENT_TYPES

if TYPE_CHECKING:
    from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
        ObservabilityRecorder,
    )

pytestmark = pytest.mark.unit

HOOKS = AppliedHooks("build-it", "2.1.358", "d" * 64, ("guard", "finish"), ("finish",))


async def _launch(record: AsyncMock, hooks: AppliedHooks | None) -> None:
    writer = cast("ObservabilityRecorder", MagicMock(record_observation=record))
    runtime = PhaseRuntime(capture_port=None, session_store=None, writer=writer, ledger=None)
    runtime.attach_workspace(
        "p",
        workspace=MagicMock(
            execution_id="e", workspace_id="w", isolation_handle=MagicMock(runtime=None)
        ),
        workspace_cm=MagicMock(),
        agent_env={},
        claude_cmd=[],
        delivers_repo_changes=False,
        served=ServedLaunch(ServedRecipe("Work.", "/usr/bin", hooks=hooks)),
    )
    launch = runtime.launch("p", session_id="s")
    assert launch.served is not None
    assert launch.served.recipe.hooks is hooks
    await runtime.record_launch("p")


async def test_the_session_names_the_hooks_and_the_gates_that_were_not_run() -> None:
    record = AsyncMock()
    await _launch(record, HOOKS)
    record.assert_awaited_once_with(
        session_id="s",
        observation_type=ObservationType.RECIPE_HOOKS,
        data={
            "recipe": "build-it",
            "harness_version": "2.1.358",
            "digest": "d" * 64,
            "hooks": ("guard", "finish"),
            "exit_gates_not_run": ("finish",),
        },
        execution_id="e",
        phase_id="p",
        workspace_id="w",
    )


async def test_a_phase_without_hooks_says_nothing() -> None:
    record = AsyncMock()
    await _launch(record, None)
    record.assert_not_awaited()


async def test_a_failed_write_does_not_fail_the_phase() -> None:
    await _launch(AsyncMock(side_effect=ConnectionError("down")), HOOKS)


def test_the_write_path_accepts_the_type() -> None:
    assert str(ObservationType.RECIPE_HOOKS) == RECIPE_HOOKS
    assert RECIPE_HOOKS in VALID_EVENT_TYPES
