"""Port interface for workspace lifecycle management.

Per ADR-023: Workspace-First Execution Model, agents MUST run inside isolated
workspaces. This port defines the contract for workspace creation and management.
"""

from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Protocol

from syn_shared.platform_access import PlatformScope

if TYPE_CHECKING:
    from syn_adapters.workspace_backends.service import ManagedWorkspace
    from syn_domain.contexts.orchestration._shared.workspace_resources import (
        WorkspaceResourceRequest,
    )


class WorkspaceServicePort(Protocol):
    """Domain service port for workspace lifecycle management.

    Per ADR-021 (Isolated Workspace Architecture) and ADR-023 (Workspace-First
    Execution Model), agents execute inside isolated environments (Docker containers,
    Firecracker VMs, etc.).

    This port abstracts the workspace backend implementation details, allowing:
    - Docker isolation (default)
    - Firecracker VMs (future)
    - gVisor sandboxing (future)
    - Local workspace (test only)
    """

    def create_workspace(
        self,
        execution_id: str,
        workflow_id: str | None = None,
        phase_id: str | None = None,
        *,
        with_sidecar: bool = True,
        inject_tokens: bool = False,
        capture_session_id: str | None = None,
        platform_access: PlatformScope = PlatformScope.READ,
        eval_id: str | None = None,
        resources: "WorkspaceResourceRequest | None" = None,
        recipe_hooks: bool = False,
    ) -> AbstractAsyncContextManager["ManagedWorkspace"]:
        """Create an isolated workspace for agent execution.

        The workspace provides:
        - Isolated filesystem (mounted from host)
        - Setup phase for secrets (ADR-024)
        - Artifact injection/collection (ADR-036)
        - Event streaming (ADR-029)

        Args:
            execution_id: The execution ID for this workspace.
            workflow_id: Optional workflow ID for context.
            phase_id: Optional phase ID for context.
            with_sidecar: Whether to start token vending sidecar (deprecated - use setup phase).
            inject_tokens: Whether to inject tokens (deprecated - use setup phase).
            platform_access: The scope of the workspace's platform token, as
                the phase declared it (ADR-072, #1744).
            eval_id: The eval the execution belongs to. An EVAL token can
                launch into or score that eval and no other (#1744).
            resources: What the phase asked its workspace to be, e.g.
                ``memory_mb`` (okrs-51p.30). None or empty: the deployment
                default. A request above the deployment ceiling raises
                ``WorkspaceMemoryOverCapError`` before any container exists.
            recipe_hooks: Whether the phase runs with a recipe, whose hooks need
                a directory that the agent cannot write to (ADR-081 D7).

        Returns:
            AsyncContextManager that yields ManagedWorkspace.
            The workspace is automatically destroyed on context exit.

        Example:
            async with workspace_service.create_workspace(execution_id="exec-123") as ws:
                # Run setup phase with secrets (ADR-024)
                await ws.run_setup_phase(secrets)

                # Execute agent
                async for line in ws.stream(["claude", "-p", "Hello"]):
                    process_event(line)

                # Collect artifacts
                artifacts = await ws.collect_files(patterns=["artifacts/output/**/*"])
            # Workspace destroyed here
        """
        ...
