"""What each phase's collections stored, two ways (#1006).

A mixin of `WorkflowExecutionAggregate`, which is the only class that may use
it, as `retention_handlers` is: it runs against the aggregate's replayed state.

The two records answer different questions and must not be merged:

- ``_phase_artifact_ids`` accumulates every collection of a phase. It is what a
  resume inherits (ADR-014 s7), read by `resume_rules`.
- ``collected_artifact_ids`` keeps only the LATEST collection, in the order it
  named its artifacts. It is what a restart hands forward: one successful
  collection, never a mix of two, and never a row no collection named.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


class CollectionRecord:
    """Each phase's collections, over the aggregate's own replayed state."""

    # Replaced, never mutated, so the class default is never shared state.
    _latest_collections: Mapping[str, tuple[str, ...]] = MappingProxyType({})

    if TYPE_CHECKING:
        # Owned and initialised by `WorkflowExecutionAggregate`.
        _phase_artifact_ids: dict[str, list[str]]

    @property
    def collected_artifact_ids(self) -> Mapping[str, tuple[str, ...]]:
        """phase_id -> the ordered ids its latest collection named.

        A phase absent here was never collected by this run: recorded before
        `ArtifactsCollectedForPhase` existed, inherited by a resume, or retried
        since its last collection.
        """
        return self._latest_collections

    def _record_collection(self, phase_id: str, artifact_ids: Sequence[str]) -> None:
        """One `ArtifactsCollectedForPhase`: joins the resume record, replaces the latest."""
        self._phase_artifact_ids.setdefault(phase_id, []).extend(artifact_ids)
        self._latest_collections = {**self._latest_collections, phase_id: tuple(artifact_ids)}

    def _forget_attempt(self, phase_id: str) -> None:
        """An abandoned attempt's collections go with it, from both records."""
        self._phase_artifact_ids.pop(phase_id, None)
        self._latest_collections = {
            phase: ids for phase, ids in self._latest_collections.items() if phase != phase_id
        }
