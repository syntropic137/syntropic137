"""Errors in the artifacts context's own language, importable from its domain."""

from __future__ import annotations


class ArtifactStorageError(Exception):
    """An artifact's content could not be stored or retrieved.

    The port's failure contract, declared here so callers can name it. Without
    it the only honest catch at a call site is ``except Exception``, which also
    swallows the caller's own bugs - a typo in a keyword argument reads exactly
    like a backend outage and degrades just as quietly. Implementations raise
    this or a subclass for every failure that is the storage's, and let
    everything else through.

    Lives in ``_shared`` rather than ``ports/`` so the domain's own query
    service can name it when it reads a binary artifact's bytes (#990): the
    domain may not import from ``ports/``. The port module re-exports it.
    """


class CollectedArtifactsNotReadableError(Exception):
    """Artifact ids a phase's collection named are not in the read model (#2417).

    The projection is eventually consistent, so an id the execution recorded
    can be briefly unreadable. Dropping it would make the next file the head,
    and so the phase's ``<phase-id>.md`` alias: a wrong deliverable, not a
    missing one. So the query raises this on the read that misses one, never
    polling the projection to wait, and the provision fails naming the ids
    instead of injecting a substitute. A retry or resume reads again.

    ``missing`` maps phase id -> the ids it named that could not be read.
    """

    def __init__(self, *, execution_id: str, missing: dict[str, tuple[str, ...]]) -> None:
        listed = "; ".join(f"{phase}: {', '.join(ids)}" for phase, ids in sorted(missing.items()))
        super().__init__(
            f"Execution {execution_id}: collected artifact(s) not readable from the "
            f"artifact projection ({listed}). The phase is not "
            f"provisioned with a substitute deliverable; resume once the projection "
            f"has caught up."
        )
        self.execution_id = execution_id
        self.missing = missing
