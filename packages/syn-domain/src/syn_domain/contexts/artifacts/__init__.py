"""Artifacts bounded context - stores workflow phase outputs.

Public API for cross-context consumers (ADR-062). This context provides
aggregates, commands, and events for storing artifacts produced by workflow
phases.

Usage:
    from syn_domain.contexts.artifacts import (
        ArtifactAggregate,
        CreateArtifactCommand,
        ArtifactType,
    )

    # Create artifact
    artifact = ArtifactAggregate()
    artifact.create_artifact(CreateArtifactCommand(
        workflow_id="wf-123",
        phase_id="research",
        artifact_type=ArtifactType.RESEARCH_SUMMARY,
        content="# Research Summary\\n\\n...",
        title="Research findings on AI agents",
    ))
"""

from syn_domain.contexts.artifacts._shared import (
    UNREPORTED_AGENT,
    AgentIdentity,
    ArtifactAggregate,
    ArtifactType,
    ContentType,
    PhaseOutputFile,
    compute_content_hash,
    primary_text,
)
from syn_domain.contexts.artifacts._shared.errors import CollectedArtifactsNotReadableError
from syn_domain.contexts.artifacts.domain.aggregate_artifact.ArtifactAggregate import (
    MAX_INLINE_TEXT_BYTES,
)
from syn_domain.contexts.artifacts.domain.commands.DeleteArtifactCommand import (
    DeleteArtifactCommand,
)
from syn_domain.contexts.artifacts.domain.commands.RecoverArtifactCreationTimeCommand import (
    RecoverArtifactCreationTimeCommand,
)
from syn_domain.contexts.artifacts.domain.commands.UpdateArtifactCommand import (
    UpdateArtifactCommand,
)
from syn_domain.contexts.artifacts.domain.events.ArtifactCreationTimeRecoveredEvent import (
    ArtifactCreationTimeRecoveredEvent,
)
from syn_domain.contexts.artifacts.domain.read_models import (
    ArtifactSummary,
)
from syn_domain.contexts.artifacts.domain.services import (
    ArtifactQueryService,
    ArtifactQueryServiceProtocol,
)
from syn_domain.contexts.artifacts.ports.ArtifactContentStoragePort import (
    ArtifactContentStoragePort,
    ArtifactStorageError,
)
from syn_domain.contexts.artifacts.slices.create_artifact import (
    MIN_ARTIFACT_CONTENT_LENGTH,
    ArtifactCreatedEvent,
    CreateArtifactCommand,
)
from syn_domain.contexts.artifacts.slices.create_artifact.CreateArtifactHandler import (
    CreateArtifactHandler,
)
from syn_domain.contexts.artifacts.slices.get_artifact import GetArtifactHandler
from syn_domain.contexts.artifacts.slices.manage_artifact.ManageArtifactHandler import (
    ManageArtifactHandler,
)
from syn_domain.contexts.artifacts.slices.upload_artifact import (
    ArtifactUploadedEvent,
    UploadArtifactCommand,
)

__all__ = [
    "MAX_INLINE_TEXT_BYTES",
    "MIN_ARTIFACT_CONTENT_LENGTH",
    "UNREPORTED_AGENT",
    "AgentIdentity",
    "ArtifactAggregate",
    "ArtifactContentStoragePort",
    "ArtifactCreatedEvent",
    "ArtifactCreationTimeRecoveredEvent",
    "ArtifactQueryService",
    "ArtifactQueryServiceProtocol",
    "ArtifactStorageError",
    "ArtifactSummary",
    "ArtifactType",
    "ArtifactUploadedEvent",
    "CollectedArtifactsNotReadableError",
    "ContentType",
    "CreateArtifactCommand",
    "CreateArtifactHandler",
    "DeleteArtifactCommand",
    "GetArtifactHandler",
    "ManageArtifactHandler",
    "PhaseOutputFile",
    "RecoverArtifactCreationTimeCommand",
    "UpdateArtifactCommand",
    "UploadArtifactCommand",
    "compute_content_hash",
    "primary_text",
]
