"""A collected id the projection cannot read yet is never replaced by the next row (#2417).

The artifact projection lags the execution aggregate. Reproduced here: the
collection names its ids, and the head row is absent from the projection.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from syn_domain.contexts.artifacts import (
    ArtifactQueryService,
    ArtifactSummary,
    CollectedArtifactsNotReadableError,
)
from syn_domain.contexts.orchestration.domain.aggregate_execution.start_pins import (
    InheritedPhase,
    ResumeOrigin,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ArtifactCollector import (
    ArtifactCollector,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.resume_handoff import (
    InheritanceUnavailableError,
    inherited_outputs,
)

pytestmark = pytest.mark.unit

_T0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=UTC)
_PHASE = "research"
_ALIAS = f"artifacts/input/{_PHASE}.md"
_REREADS = 2
_COLLECTED = {_PHASE: ("head", "notes")}


def _row(id_: str, content: str, minute: int) -> ArtifactSummary:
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
        is_primary_deliverable=False,
        source_path=f"artifacts/output/{id_}.md",
    )


_HEAD = _row("head", "the deliverable", 0)
_NOTES = _row("notes", "side notes", 1)


def _query(*reads: list[ArtifactSummary]) -> tuple[ArtifactQueryService, AsyncMock]:
    """A service over a projection answering ``reads`` in turn, the last one forever."""
    answers = [*reads, *([reads[-1]] * (_REREADS + 1))]
    read = AsyncMock(side_effect=answers)
    service = ArtifactQueryService(
        Mock(get_by_execution=read), rereads=_REREADS, reread_delay_seconds=0
    )
    return service, read


async def _inject(query: ArtifactQueryService) -> tuple[dict[str, bytes], Mock]:
    workspace = Mock(inject_files=AsyncMock())
    await ArtifactCollector(None, None, query).inject_from_previous_phases_explicit(  # type: ignore[arg-type]  # repo unused by injection
        workspace, [_PHASE], {}, execution_id="exec-1", collected_artifact_ids=_COLLECTED
    )
    injected = dict(f for call in workspace.inject_files.await_args_list for f in call.args[0])
    return injected, workspace


async def test_an_unreadable_head_fails_by_name_and_injects_no_substitute() -> None:
    query, read = _query([_NOTES])
    workspace = Mock(inject_files=AsyncMock())
    with pytest.raises(CollectedArtifactsNotReadableError, match=r"research: head") as raised:
        await ArtifactCollector(None, None, query).inject_from_previous_phases_explicit(  # type: ignore[arg-type]  # repo unused by injection
            workspace, [_PHASE], {}, execution_id="exec-1", collected_artifact_ids=_COLLECTED
        )
    assert raised.value.missing == {_PHASE: ("head",)}
    assert read.await_count == _REREADS + 1
    workspace.inject_files.assert_not_awaited()


async def test_a_head_that_appears_on_a_reread_is_the_alias() -> None:
    query, read = _query([_NOTES], [_HEAD, _NOTES])
    injected, _ = await _inject(query)
    assert injected[_ALIAS] == b"the deliverable"
    assert read.await_count == 2


async def test_an_unreadable_non_head_fails_rather_than_shortening_the_tree() -> None:
    query, _ = _query([_HEAD])
    with pytest.raises(CollectedArtifactsNotReadableError) as raised:
        await _inject(query)
    assert raised.value.missing == {_PHASE: ("notes",)}


async def test_the_prompt_alias_is_never_substituted_either() -> None:
    query, _ = _query([_NOTES])
    with pytest.raises(CollectedArtifactsNotReadableError):
        await query.get_for_phase_injection("exec-1", [_PHASE], collected_artifact_ids=_COLLECTED)


async def test_a_read_row_without_content_is_not_missing() -> None:
    """A row ``keep`` rejects was read; only an absent row is unreadable."""
    query, read = _query([_HEAD, _row("notes", "", 1)])
    injected, _ = await _inject(query)
    assert injected[_ALIAS] == b"the deliverable"
    assert read.await_count == 1


async def test_a_resume_refuses_an_inheritance_missing_its_head() -> None:
    """The resume path selects by id too, and would rank ``notes`` to the head."""
    query, read = _query([_NOTES])
    origin = ResumeOrigin(
        parent_execution_id="exec-1",
        inherited_phases=[InheritedPhase(phase_id=_PHASE, artifact_ids=["head", "notes"])],
        resume_phase_id="plan",
    )
    with pytest.raises(InheritanceUnavailableError, match=r"research: head"):
        await inherited_outputs(query, origin)
    assert read.await_count == _REREADS + 1
