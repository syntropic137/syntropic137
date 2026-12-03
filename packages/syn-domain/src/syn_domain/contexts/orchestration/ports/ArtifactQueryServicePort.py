"""Port interface for querying artifacts from projections.

This port provides read-only access to artifact projections for multi-phase
workflows. Artifacts from previous phases are injected into subsequent phase prompts.
"""

from collections.abc import Mapping, Sequence
from typing import Protocol

from syn_domain.contexts.artifacts import ArtifactSummary, PhaseOutputFile


class ArtifactQueryServicePort(Protocol):
    """Port for querying artifacts from the artifact projection.

    This port is REQUIRED for multi-phase workflows. It queries the
    artifact_list projection to retrieve phase outputs for injection
    into subsequent phase prompts.

    Example workflow:
    - Phase 1 (Research): Creates artifact with research findings
    - Phase 2 (Planning): Injects Phase 1 artifact into prompt
    - Phase 3 (Implementation): Injects Phase 1 + Phase 2 artifacts
    """

    async def get_for_phase_injection(
        self,
        execution_id: str,
        completed_phase_ids: list[str],
        collected_artifact_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, str]:
        """Get artifact content for injecting into phase prompts.

        Retrieves artifacts from completed phases for the given execution.
        Returns a mapping of phase_id -> artifact_content for prompt substitution.

        Args:
            execution_id: The execution ID to query artifacts for.
            completed_phase_ids: List of phase IDs that have completed
                (in order of execution).

        Returns:
            Dictionary mapping phase_id to artifact content (str).
            Only includes the primary/latest artifact for each phase.

        Example:
            # After Phase 1 and Phase 2 complete
            phase_outputs = await artifact_query.get_for_phase_injection(
                execution_id="exec-123",
                completed_phase_ids=["research", "planning"],
            )
            # Returns: {
            #     "research": "# Research Findings\n...",
            #     "planning": "# Implementation Plan\n...",
            # }

            # Use in prompt template:
            # prompt = f'''
            # Based on the research:
            # {phase_outputs["research"]}
            #
            # And the plan:
            # {phase_outputs["planning"]}
            #
            # Implement the solution.
            # '''
        """
        ...

    async def get_files_for_phase_injection(
        self,
        execution_id: str,
        completed_phase_ids: list[str],
        collected_artifact_ids: Mapping[str, Sequence[str]] | None = None,
    ) -> dict[str, list[PhaseOutputFile]]:
        """Get EVERY file each completed phase produced, with its source path.

        ``get_for_phase_injection`` above answers "what one string do I paste
        into the prompt". This answers "what directory did that phase write",
        which is the unit a phase actually outputs (issue #988). Keeping them
        separate is deliberate: collapsing the tree to one string is correct
        for a prompt and lossy for a workspace.

        Args:
            execution_id: The execution ID to query artifacts for.
            completed_phase_ids: List of phase IDs that have completed.
            collected_artifact_ids: phase_id -> the ordered artifact ids its
                latest ``ArtifactsCollectedForPhase`` named. Such a phase hands
                forward exactly those artifacts in that order, the head being
                its alias; rows nobody collected never take part (#1006). A
                phase absent here (recorded before the event existed) falls
                back to ranking the phase's rows.

        Returns:
            Dictionary mapping phase_id to that phase's files. A file created
            before ArtifactCreated v5 has ``source_path`` None, meaning its
            original path was never recorded and cannot be recovered.
        """
        ...

    async def get_files_for_artifacts(
        self,
        execution_id: str,
        phase_artifact_ids: Mapping[str, Sequence[str]],
    ) -> dict[str, list[PhaseOutputFile]]:
        """The files of exactly these artifacts, per phase they were named under.

        What a resume hands forward from its parent (ADR-014 s7): the artifacts
        the parent KEPT for each inherited phase, not every artifact that
        phase's attempts ever produced.

        Args:
            execution_id: The execution that produced the artifacts.
            phase_artifact_ids: phase_id -> the artifact ids it kept.

        Returns:
            Dictionary mapping phase_id to those artifacts' files.
        """
        ...

    async def get_by_execution(
        self,
        execution_id: str,
    ) -> list[ArtifactSummary]:
        """Get all artifacts for an execution.

        Args:
            execution_id: The execution ID to query artifacts for.

        Returns:
            List of ArtifactSummary objects (from projection).
        """
        ...
