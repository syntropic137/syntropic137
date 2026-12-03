"""What each completed phase produced, for the next phase's workspace (#1149, #1006).

Moved out of `ArtifactCollector`, which injects and collects: deciding which
source answers for a phase is a separate decision, and the one a restart
depends on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_domain.contexts.artifacts import PhaseOutputFile

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from syn_domain.contexts.artifacts.domain.services.artifact_query_service import (
        ArtifactQueryServiceProtocol,
    )


async def resolve_phase_outputs(
    query_service: ArtifactQueryServiceProtocol | None,
    completed_phase_ids: list[str],
    phase_files: dict[str, list[PhaseOutputFile]],
    phase_outputs: dict[str, str],
    execution_id: str,
    collected_artifact_ids: Mapping[str, Sequence[str]] | None,
) -> dict[str, list[PhaseOutputFile]]:
    """What each completed phase produced. The single authority (#1149).

    Every shape the next workspace receives is derived from this one
    answer. There used to be a second resolution, for the flat alias
    alone, with its own cache-then-projection fallback; nothing forced
    the two to agree and they did not have to fail together, so a phase
    could resolve as files and not as an output string and arrive with a
    tree and no alias.

    Sources in order of how much they know, first hit wins per phase:
    the caller's file cache, the projection, then the caller's pre-#988
    primary string. The last is a tree of one file with no recorded path
    - the same shape a pre-v5 artifact has, and it reaches the next phase
    the same way, through the alias only.

    The projection is not asked for the alias separately because it
    cannot answer differently: ``get_files_for_phase_injection`` selects
    rows the same way as ``get_for_phase_injection`` and returns the
    latter's answer as its first entry. For a phase in
    ``collected_artifact_ids`` that is its latest collection, in recorded
    order, which is what the live cache holds (#1006); ranking the phase's
    rows is the fallback for a phase recorded before collections were.
    """
    resolved = {pid: phase_files[pid] for pid in completed_phase_ids if pid in phase_files}
    missing = [pid for pid in completed_phase_ids if pid not in resolved]
    if missing and query_service:
        resolved.update(
            await query_service.get_files_for_phase_injection(
                execution_id=execution_id,
                completed_phase_ids=missing,
                collected_artifact_ids=collected_artifact_ids,
            )
        )
    for phase_id in completed_phase_ids:
        if phase_id not in resolved and phase_id in phase_outputs:
            resolved[phase_id] = [
                PhaseOutputFile(source_path=None, content=phase_outputs[phase_id])
            ]
    return resolved
