"""After a restart, a phase hands forward its collection, not a ranking of rows (#1006).

The cold path rebuilds a completed phase's output from the artifact
projection. Ranking that phase's rows let a crashed attempt's draft, an
unfinished phase's partial or an external writer's artifact beat the
successful collection, because each of them is also flagged primary and was
created earlier. These tests drive the real chain a restart takes: the
aggregate replays `ArtifactsCollectedForPhase`, the collector resolves the
phase through the real `ArtifactQueryService`, and what lands in the next
workspace is compared with what the live path would have injected.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from syn_domain.contexts.artifacts._shared.value_objects import PhaseOutputFile
from syn_domain.contexts.artifacts.domain.read_models.artifact_summary import ArtifactSummary
from syn_domain.contexts.artifacts.domain.services.artifact_query_service import (
    ArtifactQueryService,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.WorkflowExecutionAggregate import (
    WorkflowExecutionAggregate,
)
from syn_domain.contexts.orchestration.domain.events.ArtifactsCollectedForPhaseEvent import (
    ArtifactsCollectedForPhaseEvent,
)
from syn_domain.contexts.orchestration.domain.events.PhaseRetryScheduledEvent import (
    PhaseRetryScheduledEvent,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ArtifactCollector import (
    ArtifactCollector,
)

pytestmark = pytest.mark.unit

_T0 = datetime(2026, 12, 3, 12, 0, 0, tzinfo=UTC)
_PHASE = "research"
_DELIVERABLE = "artifacts/output/deliverable.md"
_ALIAS = f"artifacts/input/{_PHASE}.md"


def _row(
    artifact_id: str, content: str, *, path: str | None, minute: int, primary: bool
) -> ArtifactSummary:
    return ArtifactSummary(
        id=artifact_id,
        workflow_id="wf-1",
        execution_id="exec-1",
        session_id="sess-1",
        phase_id=_PHASE,
        artifact_type="markdown",
        name=artifact_id,
        created_at=_T0 + timedelta(minutes=minute),
        content=content,
        is_primary_deliverable=primary,
        source_path=path,
    )


def _collected(*artifact_ids: str) -> ArtifactsCollectedForPhaseEvent:
    return ArtifactsCollectedForPhaseEvent(
        workflow_id="wf-1",
        execution_id="exec-1",
        phase_id=_PHASE,
        artifact_ids=list(artifact_ids),
        collected_at=_T0,
    )


def _replayed(*events: ArtifactsCollectedForPhaseEvent) -> WorkflowExecutionAggregate:
    aggregate = WorkflowExecutionAggregate()
    for event in events:
        aggregate.on_artifacts_collected_for_phase(event)
    return aggregate


@dataclass
class _Projection:
    rows: list[ArtifactSummary]

    async def get_by_execution(self, execution_id: str) -> list[ArtifactSummary]:
        del execution_id
        return list(self.rows)


@dataclass
class _Workspace:
    injected: dict[str, bytes] = field(default_factory=dict)

    async def inject_files(self, files: list[tuple[str, bytes]]) -> None:
        self.injected.update(files)


async def _inject(
    rows: list[ArtifactSummary],
    aggregate: WorkflowExecutionAggregate,
    live: list[PhaseOutputFile] | None = None,
) -> dict[str, bytes]:
    """What the next phase's workspace receives: from the live cache when given, else cold."""
    query = ArtifactQueryService(_Projection(rows))
    collector = ArtifactCollector(None, None, query)  # type: ignore[arg-type]  # repo unused by injection
    workspace = _Workspace()
    await collector.inject_from_previous_phases_explicit(
        workspace,  # type: ignore[arg-type]  # structural: inject_files only
        [_PHASE],
        {},
        execution_id="exec-1",
        phase_files={_PHASE: live} if live else None,
        collected_artifact_ids=aggregate.collected_artifact_ids,
    )
    return workspace.injected


class TestColdInjectionHandsForwardTheCollection:
    @pytest.mark.asyncio
    async def test_a_crashed_attempts_draft_loses_to_the_retrys_collection(self) -> None:
        """(a) Attempt one stored its draft and crashed before its event."""
        rows = [
            _row("a1-draft", "draft", path=_DELIVERABLE, minute=0, primary=True),
            _row("a2-final", "final", path=_DELIVERABLE, minute=5, primary=True),
        ]
        aggregate = _replayed(_collected("a2-final"))
        live = [PhaseOutputFile(source_path=_DELIVERABLE, content="final")]

        cold = await _inject(rows, aggregate)

        assert cold[_ALIAS] == b"final"
        assert cold == await _inject(rows, aggregate, live=live)

    @pytest.mark.asyncio
    async def test_an_unfinished_phases_partial_loses_to_the_later_collection(self) -> None:
        """(b) The unfinished-phase path stores its head primary and emits no event."""
        rows = [
            _row("partial-head", "partial", path=_DELIVERABLE, minute=0, primary=True),
            _row(
                "partial-notes",
                "scratch",
                path="artifacts/output/notes.md",
                minute=0,
                primary=False,
            ),
            _row("collected", "collected", path=_DELIVERABLE, minute=9, primary=True),
        ]

        cold = await _inject(rows, _replayed(_collected("collected")))

        assert cold[_ALIAS] == b"collected"
        assert b"partial" not in cold.values()
        assert b"scratch" not in cold.values()

    @pytest.mark.asyncio
    async def test_an_external_artifact_for_the_phase_cannot_become_the_alias(self) -> None:
        """(c) `CreateArtifactCommand` from outside the collector defaults to primary."""
        rows = [
            _row("external", "external", path=None, minute=-60, primary=True),
            _row("external-file", "external file", path=_DELIVERABLE, minute=-60, primary=True),
            _row("collected", "collected", path=_DELIVERABLE, minute=0, primary=True),
        ]

        cold = await _inject(rows, _replayed(_collected("collected")))

        assert cold[_ALIAS] == b"collected"
        assert set(cold.values()) == {b"collected"}

    @pytest.mark.asyncio
    async def test_duplicate_source_paths_give_the_collected_tree_in_any_row_order(self) -> None:
        """(d) Identical trees for both orderings, AND the collected content in them."""
        rows = [
            _row(
                "orphan-report", "orphan", path="artifacts/output/report.md", minute=0, primary=True
            ),
            _row(
                "report", "final report", path="artifacts/output/report.md", minute=3, primary=True
            ),
            _row(
                "appendix", "appendix", path="artifacts/output/appendix.md", minute=3, primary=False
            ),
        ]
        aggregate = _replayed(_collected("report", "appendix"))

        forward = await _inject(rows, aggregate)
        backward = await _inject(list(reversed(rows)), aggregate)

        assert forward == backward
        assert sorted(forward.values()) == [b"appendix", b"final report", b"final report"]

    @pytest.mark.asyncio
    async def test_a_second_collection_replaces_the_first_rather_than_joining_it(self) -> None:
        """Only the LATEST collection is authoritative; two must never mix."""
        rows = [
            _row("first", "first", path="artifacts/output/first.md", minute=0, primary=True),
            _row("second", "second", path=_DELIVERABLE, minute=5, primary=True),
        ]

        cold = await _inject(rows, _replayed(_collected("first"), _collected("second")))

        assert cold[_ALIAS] == b"second"
        assert b"first" not in cold.values()

    @pytest.mark.asyncio
    async def test_a_phase_recorded_before_the_event_existed_falls_back_to_the_ranking(
        self,
    ) -> None:
        """(e) A legacy phase has rows and no collection event, and still injects."""
        rows = [
            _row("later", "secondary", path="artifacts/output/b.md", minute=5, primary=False),
            _row("primary", "deliverable", path=_DELIVERABLE, minute=0, primary=True),
        ]

        cold = await _inject(rows, _replayed())

        assert cold[_ALIAS] == b"deliverable"
        assert b"secondary" in cold.values()


def test_a_retry_drops_the_abandoned_attempts_collection() -> None:
    aggregate = _replayed(_collected("attempt-one"))
    aggregate.on_phase_retry_scheduled(
        PhaseRetryScheduledEvent(
            workflow_id="wf-1",
            execution_id="exec-1",
            phase_id=_PHASE,
            attempt=2,
            reason="crashed",
            scheduled_at=_T0,
        )
    )

    assert _PHASE not in aggregate.collected_artifact_ids
