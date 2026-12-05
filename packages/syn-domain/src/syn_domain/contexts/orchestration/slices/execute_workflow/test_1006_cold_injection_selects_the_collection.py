"""After a restart, a phase hands forward its collection, not a ranking of rows (#1006).

A real aggregate replays `ArtifactsCollectedForPhase` into a real collector and query.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from syn_domain.contexts.artifacts import ArtifactQueryService, ArtifactSummary, PhaseOutputFile
from syn_domain.contexts.orchestration.domain.aggregate_execution.WorkflowExecutionAggregate import (
    WorkflowExecutionAggregate,
)
from syn_domain.contexts.orchestration.domain.events import (
    ArtifactsCollectedForPhaseEvent,
    PhaseRetryScheduledEvent,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ArtifactCollector import (
    ArtifactCollector,
)

pytestmark = pytest.mark.unit

_T0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
_PHASE = "research"
_OUT = "artifacts/output/deliverable.md"
_ALIAS = f"artifacts/input/{_PHASE}.md"


def _row(id_: str, content: str, path: str | None, minute: int, primary: bool) -> ArtifactSummary:
    return ArtifactSummary(
        id=id_,
        workflow_id="wf-1",
        execution_id="exec-1",
        session_id="sess-1",
        phase_id=_PHASE,
        artifact_type="markdown",
        name=id_,
        created_at=_T0 + timedelta(minutes=minute),
        content=content,
        is_primary_deliverable=primary,
        source_path=path,
    )


def _replayed(*collections: list[str]) -> WorkflowExecutionAggregate:
    aggregate = WorkflowExecutionAggregate()
    for ids in collections:
        event = ArtifactsCollectedForPhaseEvent.model_construct(phase_id=_PHASE, artifact_ids=ids)
        aggregate.on_artifacts_collected_for_phase(event)
    return aggregate


async def _inject(
    rows: list[ArtifactSummary],
    aggregate: WorkflowExecutionAggregate,
    live: list[PhaseOutputFile] | None = None,
) -> dict[str, bytes]:
    """What the next workspace receives: from the live cache when given, else cold."""
    query = ArtifactQueryService(Mock(get_by_execution=AsyncMock(return_value=rows)))
    workspace = Mock(inject_files=AsyncMock())
    await ArtifactCollector(None, None, query).inject_from_previous_phases_explicit(  # type: ignore[arg-type]  # repo unused by injection
        workspace,
        [_PHASE],
        {},
        execution_id="exec-1",
        phase_files={_PHASE: live} if live else None,
        collected_artifact_ids=aggregate.collected_artifact_ids,
    )
    return dict(f for call in workspace.inject_files.await_args_list for f in call.args[0])


@pytest.mark.parametrize(
    ("rows", "collections"),
    [
        pytest.param(  # (a) attempt one stored its draft and crashed before its event
            [_row("a1", "draft", _OUT, 0, True)], [["collected"]], id="crashed-attempt"
        ),
        pytest.param(  # (b) the unfinished-phase path stores a primary head and no event
            [_row("partial", "partial", _OUT, 0, True), _row("notes", "x", "o/n.md", 0, False)],
            [["collected"]],
            id="unfinished-partial",
        ),
        pytest.param(  # (c) `CreateArtifactCommand` from outside defaults to primary
            [_row("ext", "external", None, -60, True), _row("ext-f", "ext", _OUT, -60, True)],
            [["collected"]],
            id="external-writer",
        ),
        pytest.param(  # only the LATEST collection counts; two never mix
            [_row("first", "first", "o/a.md", 0, True)],
            [["first"], ["collected"]],
            id="earlier-collection",
        ),
    ],
)
async def test_rows_the_latest_collection_did_not_name_never_take_part(
    rows: list[ArtifactSummary], collections: list[list[str]]
) -> None:
    collected = _row("collected", "collected", _OUT, 9, True)
    cold = await _inject([*rows, collected], aggregate := _replayed(*collections))
    assert set(cold.values()) == {b"collected"}
    live = [PhaseOutputFile(source_path=_OUT, content="collected")]
    assert cold == await _inject([*rows, collected], aggregate, live)


async def test_duplicate_source_paths_give_the_collected_tree_in_any_row_order() -> None:
    """(d) Identical trees for both orderings, AND the collected content in them."""
    report = "artifacts/output/report.md"
    rows = [
        _row("orphan", "orphan", report, 0, True),
        _row("report", "final report", report, 3, True),
        _row("appendix", "appendix", "artifacts/output/appendix.md", 3, False),
    ]
    aggregate = _replayed(["report", "appendix"])
    forward = await _inject(rows, aggregate)
    assert forward == await _inject(list(reversed(rows)), aggregate)
    assert sorted(forward.values()) == [b"appendix", b"final report", b"final report"]


async def test_a_phase_recorded_before_the_event_existed_falls_back_to_the_ranking() -> None:
    """(e) A legacy phase has rows and no collection event, and still injects."""
    rows = [_row("b", "secondary", "o/b.md", 5, False), _row("a", "deliverable", _OUT, 0, True)]
    cold = await _inject(rows, _replayed())
    assert cold[_ALIAS] == b"deliverable"
    assert b"secondary" in cold.values()


def test_a_retry_drops_the_abandoned_attempts_collection() -> None:
    aggregate = _replayed(["attempt-one"])
    aggregate.on_phase_retry_scheduled(PhaseRetryScheduledEvent.model_construct(phase_id=_PHASE))
    assert _PHASE not in aggregate.collected_artifact_ids
