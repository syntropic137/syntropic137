"""Artifact Query Service - retrieves artifacts from projections.

This service provides a clean interface for querying artifacts,
particularly for phase-to-phase artifact injection in workflow execution.

See ADR-012: Artifact Storage Architecture
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Final, NamedTuple, Protocol, runtime_checkable

from syn_domain.contexts.artifacts._shared.errors import (
    ArtifactStorageError,
    CollectedArtifactsNotReadableError,
)
from syn_domain.contexts.artifacts._shared.value_objects import ContentType, PhaseOutputFile

logger = logging.getLogger(__name__)

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    from syn_domain.contexts.artifacts.domain.read_models.artifact_summary import (
        ArtifactSummary,
    )
    from syn_domain.contexts.artifacts.ports.ArtifactContentStoragePort import (
        ArtifactContentStoragePort,
    )


def _as_instant(created: datetime | str | None) -> datetime | None:
    """A comparable UTC instant, or None if there isn't one.

    `created_at` is stored as either a datetime or an ISO string, and ISO
    strings do NOT sort chronologically: `...T10:00:00+02:00` (08:00Z)
    sorts after `...T09:00:00+00:00` (09:00Z) because "10" > "09". A naive
    value is read as UTC, which is what every writer here records.
    """
    if created is None:
        return None
    if isinstance(created, str):
        try:
            created = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            return None
    if created.tzinfo is None:
        return created.replace(tzinfo=UTC)
    return created.astimezone(UTC)


def _is_binary(artifact: ArtifactSummary) -> bool:
    """Whether the row's bytes live in object storage only (#990).

    A type this build does not know is treated as text, which is what every
    row was before binary types existed.
    """
    try:
        return ContentType(artifact.content_type or ContentType.TEXT_MARKDOWN).is_binary
    except ValueError:
        return False


def _in_storage_only(artifact: ArtifactSummary) -> bool:
    """Whether the row's content is in object storage and not in the read model.

    Binary always (#990); text when it was too large to embed in its event
    (#2042), which the event marks with an empty ``content`` and a storage_uri.
    """
    return _is_binary(artifact) or (not artifact.content and artifact.storage_uri is not None)


def _has_content(artifact: ArtifactSummary) -> bool:
    """Whether the row stands for a file that can be handed forward."""
    return bool(artifact.content) or _in_storage_only(artifact)


def _is_prompt_text(artifact: ArtifactSummary) -> bool:
    """Whether the row can be substituted into a prompt: text with content,
    inline or, when too large to embed (#2042), in object storage only."""
    return not _is_binary(artifact) and _has_content(artifact)


def _injection_rank(artifact: ArtifactSummary) -> tuple[int, int, datetime, str]:
    """Rank candidates for a phase's flat alias. Lower wins.

    Explicit primary first; then earliest-created, which reproduces what
    the live path chose for executions written before the flag existed.
    Rows with no usable timestamp sort last, and the artifact id is a
    final tiebreak so two such rows still resolve the same way on every
    query rather than falling back to row order.
    """
    primary = 0 if artifact.is_primary_deliverable else 1
    instant = _as_instant(artifact.created_at)
    if instant is None:
        return (primary, 1, _EPOCH, artifact.id)
    return (primary, 0, instant, artifact.id)


class _PhaseRows(NamedTuple):
    """The rows each phase hands forward, and the named ids the read could not see."""

    rows: dict[str, list[ArtifactSummary]]
    #: phase id -> ids its collection named that are not in the projection (#2417).
    unreadable: dict[str, tuple[str, ...]]


def _rows_by_phase(
    artifacts: list[ArtifactSummary],
    completed_phase_ids: Sequence[str],
    collected_artifact_ids: Mapping[str, Sequence[str]],
    keep: Callable[[ArtifactSummary], bool],
) -> _PhaseRows:
    """The rows each completed phase hands forward, its alias at the head (#1006).

    A phase in ``collected_artifact_ids`` IS its latest collection: exactly the
    rows that ``ArtifactsCollectedForPhase`` named, in recorded order. A crashed
    attempt's draft, a partial or an external writer's row never takes part.
    A phase absent from it predates the event, and falls back to its rows
    ranked by ``_injection_rank`` (#997), as it was always injected.

    A named id with no row is reported, never skipped (#2417): skipping the
    head would make the next file the alias. A row ``keep`` rejects is read and
    is not missing.
    """
    by_id = {artifact.id: artifact for artifact in artifacts}
    rows: dict[str, list[ArtifactSummary]] = {}
    unreadable: dict[str, tuple[str, ...]] = {}
    for phase_id in completed_phase_ids:
        if phase_id in collected_artifact_ids:
            ids = collected_artifact_ids[phase_id]
            if absent := tuple(i for i in ids if i not in by_id):
                unreadable[phase_id] = absent
                continue
            named = [by_id[i] for i in ids]
        else:
            named = sorted((a for a in artifacts if a.phase_id == phase_id), key=_injection_rank)
        kept = [artifact for artifact in named if keep(artifact)]
        if kept:
            rows[phase_id] = kept
    return _PhaseRows(rows, unreadable)


def _rows_by_artifact(
    artifacts: list[ArtifactSummary], phase_artifact_ids: Mapping[str, Sequence[str]]
) -> _PhaseRows:
    """Exactly the named rows with content, under the phase that named them."""
    by_id = {artifact.id: artifact for artifact in artifacts}
    rows: dict[str, list[ArtifactSummary]] = {}
    unreadable: dict[str, tuple[str, ...]] = {}
    for phase_id, ids in phase_artifact_ids.items():
        if absent := tuple(i for i in ids if i not in by_id):
            unreadable[phase_id] = absent
        elif kept := [by_id[i] for i in dict.fromkeys(ids) if _has_content(by_id[i])]:
            rows[phase_id] = kept
    return _PhaseRows(rows, unreadable)


#: How many times a read missing a named id is repeated before the provision
#: fails, and the first wait; each wait doubles. Bounds the stall to ~8s (#2417).
PROJECTION_REREADS: Final[int] = 5
PROJECTION_REREAD_DELAY_SECONDS: Final[float] = 0.25


class _ArtifactProjection(Protocol):
    """Protocol for the artifact projection dependency."""

    async def get_by_execution(self, execution_id: str) -> list[ArtifactSummary]: ...


@runtime_checkable
class ArtifactQueryServiceProtocol(Protocol):
    """Protocol for querying artifacts.

    This abstraction allows the WorkflowExecutionEngine to query artifacts
    without depending directly on the projection implementation.
    """

    async def get_by_execution(
        self,
        execution_id: str,
    ) -> list[ArtifactSummary]:
        """Get all artifacts for a specific execution run.

        Args:
            execution_id: The workflow execution ID

        Returns:
            List of artifacts created during this execution
        """
        ...

    async def get_for_phase_injection(
        self,
        execution_id: str,
        completed_phase_ids: list[str],
        *,
        collected_artifact_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        """Get artifacts from completed phases for prompt injection.

        This is the primary method for retrieving previous phase outputs
        to substitute into the current phase's prompt template.

        Args:
            execution_id: The workflow execution ID
            completed_phase_ids: List of phase IDs that have completed

        Returns:
            Dict mapping phase_id -> artifact content
        """
        ...

    async def get_files_for_phase_injection(
        self,
        execution_id: str,
        completed_phase_ids: list[str],
        *,
        collected_artifact_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, list[PhaseOutputFile]]:
        """Get EVERY artifact from each completed phase, with its source path.

        The restart-safe counterpart to ``get_for_phase_injection``. That method
        returns one content string per phase, which is the right shape for
        prompt substitution and the wrong shape for reconstructing a phase's
        output directory (issue #988).

        Args:
            execution_id: The workflow execution ID
            completed_phase_ids: List of phase IDs that have completed
            collected_artifact_ids: see `_rows_by_phase` (#1006)

        Returns:
            Dict mapping phase_id -> the files that phase handed forward.
            Files predating ArtifactCreated v5 carry a ``source_path`` of None.
        """
        ...

    async def get_files_for_artifacts(
        self,
        execution_id: str,
        phase_artifact_ids: Mapping[str, Sequence[str]],
    ) -> dict[str, list[PhaseOutputFile]]:
        """The files of exactly these artifacts of an execution, per phase.

        For a resume handing forward what it inherited (ADR-014 s7): the parent
        named the artifact ids each inherited phase kept, and an attempt it
        abandoned produced others under the same phase id. Selecting by phase
        would hand those over too; selecting by id cannot.

        Args:
            execution_id: The execution that produced the artifacts
            phase_artifact_ids: phase_id -> the artifact ids it kept

        Returns:
            Dict mapping phase_id -> those artifacts' files, ranked as
            ``get_files_for_phase_injection`` ranks them.
        """
        ...


class ArtifactQueryService:
    """Service for querying artifacts from the projection store.

    Replaces in-memory phase_outputs dict with DB-backed queries.
    """

    def __init__(
        self,
        projection: _ArtifactProjection,
        content_storage: ArtifactContentStoragePort | None = None,
        *,
        rereads: int = PROJECTION_REREADS,
        reread_delay_seconds: float = PROJECTION_REREAD_DELAY_SECONDS,
    ) -> None:
        """Initialize with an artifact projection.

        Args:
            projection: The artifact projection to query (duck-typed)
            content_storage: Where a binary artifact's bytes are (#990). The
                read model holds text only, so without it a binary file is
                not handed forward on the restart path - and is logged.
            rereads: Extra reads when a named id is not readable yet (#2417).
            reread_delay_seconds: The first wait between reads; each doubles.
        """
        self._projection = projection
        self._content_storage = content_storage
        self._rereads = rereads
        self._reread_delay_seconds = reread_delay_seconds

    async def _read_named(
        self,
        execution_id: str,
        select: Callable[[list[ArtifactSummary]], _PhaseRows],
    ) -> dict[str, list[ArtifactSummary]]:
        """``select`` over the projection, re-read until every named id is in it (#2417).

        Raises:
            CollectedArtifactsNotReadableError: still missing after the last read.
        """
        delay = self._reread_delay_seconds
        selected = select(await self._projection.get_by_execution(execution_id))
        for _ in range(self._rereads):
            if not selected.unreadable:
                break
            logger.info(
                "Execution %s: named artifact(s) not readable yet %s; re-reading in %.2fs",
                execution_id,
                selected.unreadable,
                delay,
            )
            await asyncio.sleep(delay)
            delay *= 2
            selected = select(await self._projection.get_by_execution(execution_id))
        if selected.unreadable:
            raise CollectedArtifactsNotReadableError(
                execution_id=execution_id, missing=selected.unreadable
            )
        return selected.rows

    async def _files(self, rows: list[ArtifactSummary]) -> list[PhaseOutputFile]:
        """The rows as files to hand forward, in the order given.

        Text comes from the read model as before. A binary row's content is
        empty there by design (Lane 1 holds no bytes), so its bytes are read
        from object storage, which is where the collector put them (#990).
        """
        files: list[PhaseOutputFile] = []
        for row in rows:
            content = await self._content_of(row)
            if content is not None:
                files.append(PhaseOutputFile(source_path=row.source_path, content=content))
        return files

    async def _content_of(self, row: ArtifactSummary) -> str | bytes | None:
        if not _in_storage_only(row):
            return row.content
        if self._content_storage is None:
            logger.warning(
                "Artifact %s (%s) not handed forward: its content is in object storage "
                "and none is wired",
                row.id,
                row.source_path,
            )
            return None
        try:
            data = await self._content_storage.download(row.id, storage_uri=row.storage_uri)
        except ArtifactStorageError as err:
            logger.warning("Artifact %s (%s) not handed forward: %s", row.id, row.source_path, err)
            return None
        return data if _is_binary(row) else data.decode("utf-8")

    async def get_by_execution(
        self,
        execution_id: str,
    ) -> list[ArtifactSummary]:
        """Get all artifacts for a specific execution run.

        Args:
            execution_id: The workflow execution ID

        Returns:
            List of artifacts created during this execution
        """
        return await self._projection.get_by_execution(execution_id)

    async def get_for_phase_injection(
        self,
        execution_id: str,
        completed_phase_ids: list[str],
        *,
        collected_artifact_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        """Get artifacts from completed phases for prompt injection.

        The head of each phase's text rows, as `_rows_by_phase` selects them.

        Args:
            execution_id: The workflow execution ID
            completed_phase_ids: List of phase IDs that have completed
            collected_artifact_ids: see `_rows_by_phase` (#1006)

        Returns:
            Dict mapping phase_id -> artifact content
        """
        # Empty content is not a deliverable (`CreateArtifactCommand` rejects it,
        # the live cache and the tree skip it), so it is never the alias either.
        collected = collected_artifact_ids or {}
        rows = await self._read_named(
            execution_id,
            lambda found: _rows_by_phase(found, completed_phase_ids, collected, _is_prompt_text),
        )
        contents: dict[str, str] = {}
        for phase_id, (head, *_) in rows.items():
            content = await self._content_of(head)
            if isinstance(content, str):
                contents[phase_id] = content
        return contents

    async def get_files_for_phase_injection(
        self,
        execution_id: str,
        completed_phase_ids: list[str],
        *,
        collected_artifact_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, list[PhaseOutputFile]]:
        """Get every artifact from each completed phase, with its source path.

        Deliberately returns ALL artifacts per phase rather than the first
        (issue #988). ``get_for_phase_injection`` above keeps the first-only
        behaviour because its consumer - prompt substitution - genuinely wants
        one string; this one exists because the workspace handoff wants the
        whole tree, and collapsing it there silently dropped every file but one
        on the restart path.

        Which rows, in what order, is `_rows_by_phase`. Order matters:
        `ArtifactCollector._injectable` keeps the first file per path and the
        HEAD as `<phase-id>.md`.

        Args:
            execution_id: The workflow execution ID
            completed_phase_ids: List of phase IDs that have completed
            collected_artifact_ids: see `_rows_by_phase` (#1006)

        Returns:
            Dict mapping phase_id -> every file that phase handed forward.
        """
        collected = collected_artifact_ids or {}
        rows = await self._read_named(
            execution_id,
            lambda found: _rows_by_phase(found, completed_phase_ids, collected, _has_content),
        )
        return {phase_id: await self._files(phase_rows) for phase_id, phase_rows in rows.items()}

    async def get_files_for_artifacts(
        self,
        execution_id: str,
        phase_artifact_ids: Mapping[str, Sequence[str]],
    ) -> dict[str, list[PhaseOutputFile]]:
        """The files of exactly these artifacts of an execution, per phase.

        Same filter and rank as `get_files_for_phase_injection`, so the head of
        each list is the artifact a live run would have handed forward as that
        phase's alias. The phase an artifact counts for is the one it was
        NAMED under, not the one its row records.

        A named id missing from the projection is re-read and then raised, as
        for a collection (#2417): ranking the rest would promote a substitute head.
        """
        by_phase = await self._read_named(
            execution_id, lambda found: _rows_by_artifact(found, phase_artifact_ids)
        )
        return {p: await self._files(sorted(r, key=_injection_rank)) for p, r in by_phase.items()}
