"""Reprocessing an event must not grow the execution totals (#981).

Projection data is saved before its checkpoint, so a crash between the two
replays the event. The phase row was always updated idempotently; the totals
were added again, so a replay doubled them (input tokens 10 -> 20, duration
33 -> 66). The totals are now the sum of the phase rows, so any number of
replays converges on one application.
"""

from __future__ import annotations

import pytest

from syn_adapters.projection_stores import InMemoryProjectionStore
from syn_domain.contexts.orchestration.slices.get_execution_detail.projection import (
    WorkflowExecutionDetailProjection,
)

pytestmark = pytest.mark.unit

_TOTALS = (
    "total_input_tokens",
    "total_output_tokens",
    "total_cache_creation_tokens",
    "total_cache_read_tokens",
    "total_duration_seconds",
)


@pytest.fixture
def projection() -> WorkflowExecutionDetailProjection:
    return WorkflowExecutionDetailProjection(InMemoryProjectionStore())


async def _started(proj: WorkflowExecutionDetailProjection) -> None:
    await proj.on_workflow_execution_started(
        {
            "execution_id": "exec-1",
            "workflow_id": "wf",
            "workflow_name": "wf",
            "phases": [{"phase_id": "p1", "name": "p1"}, {"phase_id": "p2", "name": "p2"}],
        }
    )


def _phase_completed(phase_id: str, scale: int = 1) -> dict:
    return {
        "execution_id": "exec-1",
        "phase_id": phase_id,
        "input_tokens": 10 * scale,
        "output_tokens": 3 * scale,
        "cache_creation_tokens": 5 * scale,
        "cache_read_tokens": 7 * scale,
        "duration_seconds": 33.0 * scale,
    }


async def _totals(proj: WorkflowExecutionDetailProjection) -> dict[str, float]:
    row = await proj._store.get(proj.PROJECTION_NAME, "exec-1")
    return {field: row[field] for field in _TOTALS}


class TestReplayedEventsDoNotGrowTheTotals:
    async def test_the_981_repro_converges_on_a_single_application(
        self, projection: WorkflowExecutionDetailProjection
    ) -> None:
        """PhaseCompleted -> WorkflowCompleted, applied twice.

        The completion event carries a zero duration and no token totals, so
        neither the #979 guard nor an overwrite can hide a doubled sum.
        """
        await _started(projection)
        completed = {"execution_id": "exec-1", "completed_at": "now", "total_duration_seconds": 0.0}

        await projection.on_phase_completed(_phase_completed("p1"))
        await projection.on_workflow_completed(completed)
        once = await _totals(projection)

        await projection.on_phase_completed(_phase_completed("p1"))
        await projection.on_workflow_completed(completed)

        assert once == {
            "total_input_tokens": 10,
            "total_output_tokens": 3,
            "total_cache_creation_tokens": 5,
            "total_cache_read_tokens": 7,
            "total_duration_seconds": 33.0,
        }
        assert await _totals(projection) == once

    async def test_two_phases_sum(self, projection: WorkflowExecutionDetailProjection) -> None:
        await _started(projection)
        await projection.on_phase_completed(_phase_completed("p1"))
        await projection.on_phase_completed(_phase_completed("p2", scale=2))

        assert await _totals(projection) == {
            "total_input_tokens": 30,
            "total_output_tokens": 9,
            "total_cache_creation_tokens": 15,
            "total_cache_read_tokens": 21,
            "total_duration_seconds": 99.0,
        }

    async def test_a_rerun_phase_counts_its_latest_row_only(
        self, projection: WorkflowExecutionDetailProjection
    ) -> None:
        """Different metrics for the same phase replace, never add."""
        await _started(projection)
        await projection.on_phase_completed(_phase_completed("p1"))
        await projection.on_phase_completed(_phase_completed("p1", scale=3))

        assert await _totals(projection) == {
            "total_input_tokens": 30,
            "total_output_tokens": 9,
            "total_cache_creation_tokens": 15,
            "total_cache_read_tokens": 21,
            "total_duration_seconds": 99.0,
        }

    async def test_a_replayed_workflow_failed_counts_the_failed_phase_once(
        self, projection: WorkflowExecutionDetailProjection
    ) -> None:
        """The failed-phase roll-up (#1262) had the same accumulator."""
        await _started(projection)
        await projection.on_phase_completed(_phase_completed("p1"))
        await projection.on_phase_started(
            {"execution_id": "exec-1", "phase_id": "p2", "phase_name": "p2"}
        )
        failed = {
            "execution_id": "exec-1",
            "failed_at": "now",
            "error_message": "boom",
            "failed_phase_id": "p2",
            "failed_phase_input_tokens": 4,
            "failed_phase_output_tokens": 2,
            "failed_phase_cache_creation_tokens": 1,
            "failed_phase_cache_read_tokens": 6,
            "failed_phase_duration_seconds": 5.0,
        }
        await projection.on_workflow_failed(failed)
        await projection.on_workflow_failed(failed)

        assert await _totals(projection) == {
            "total_input_tokens": 14,
            "total_output_tokens": 5,
            "total_cache_creation_tokens": 6,
            "total_cache_read_tokens": 13,
            "total_duration_seconds": 38.0,
        }
