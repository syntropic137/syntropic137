"""Each phase's collections, a mixin of `WorkflowExecutionAggregate` only (#1006).

``_phase_artifact_ids`` accumulates every collection, for a resume; ``collected_artifact_ids``
keeps only the LATEST in recorded order, for a restart. They must not merge.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class CollectionRecord:
    # Replaced, never mutated, so the class default is never shared state.
    _latest_collections: Mapping[str, tuple[str, ...]] = MappingProxyType({})
    _phase_artifact_ids: dict[str, list[str]]  # owned by the aggregate

    @property
    def collected_artifact_ids(self) -> Mapping[str, tuple[str, ...]]:
        """phase_id -> the ordered ids its latest collection named; absent if none."""
        return self._latest_collections

    def _record_collection(self, phase_id: str, artifact_ids: Sequence[str]) -> None:
        """One `ArtifactsCollectedForPhase`: joins the resume record, replaces the latest."""
        self._phase_artifact_ids.setdefault(phase_id, []).extend(artifact_ids)
        self._latest_collections = {**self._latest_collections, phase_id: tuple(artifact_ids)}

    def _forget_attempt(self, phase_id: str) -> None:
        """An abandoned attempt's collections go with it, from both records."""
        self._phase_artifact_ids.pop(phase_id, None)
        self._latest_collections = {
            p: i for p, i in self._latest_collections.items() if p != phase_id
        }
