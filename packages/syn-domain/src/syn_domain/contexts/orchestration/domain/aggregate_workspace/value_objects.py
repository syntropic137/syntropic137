"""Value objects for workspace domain.

This module defines the core value objects for the workspace bounded context:
- Enums: IsolationBackendType, WorkspaceStatus, TokenType, CapabilityType
- Configs: IsolationConfig, SidecarConfig, SecurityPolicy
- Results: ExecutionResult, TokenInjectionResult, IsolationHandle, SidecarHandle

All value objects are immutable (frozen dataclasses) per DDD principles.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING

from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE

if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import datetime

    from syn_shared.diagnostics import SignalDeath
    from syn_shared.settings.workspace import WorkspaceRuntime

# Register MappingProxyType for copy/pickle support — required because
# Pydantic model_copy() and event sourcing deepcopy individual fields.
copy._deepcopy_dispatch[MappingProxyType] = lambda x, _memo: MappingProxyType(dict(x))  # type: ignore[attr-defined]


# =============================================================================
# ENUMS
# =============================================================================


class IsolationBackendType(StrEnum):
    """Isolation backend types matching syn-shared settings."""

    FIRECRACKER = "firecracker"
    KATA = "kata"
    GVISOR = "gvisor"
    DOCKER_HARDENED = "docker_hardened"
    CLOUD = "cloud"
    MEMORY = "memory"  # For testing only
    LOCAL = "local"  # For development only (DEPRECATED)


class WorkspaceStatus(StrEnum):
    """Workspace lifecycle status."""

    PENDING = "pending"  # Command received, not yet started
    CREATING = "creating"  # Isolation being provisioned
    READY = "ready"  # Ready for command execution
    RUNNING = "running"  # Command executing
    DESTROYING = "destroying"  # Cleanup in progress
    DESTROYED = "destroyed"  # Fully cleaned up
    ERROR = "error"  # Failed state


class TokenType(StrEnum):
    """Types of tokens that can be injected into workspace."""

    ANTHROPIC = "anthropic"  # Claude API token
    GITHUB = "github"  # GitHub App installation token
    OPENAI = "openai"  # OpenAI API token (future)
    CUSTOM = "custom"  # User-provided tokens


class CapabilityType(StrEnum):
    """Workspace capabilities that can be enabled."""

    NETWORK = "network"  # Outbound network access (via sidecar)
    GIT = "git"  # Git operations (clone, push, etc.)
    CLAUDE = "claude"  # Claude API access
    FILESYSTEM = "filesystem"  # Local filesystem access
    ARTIFACTS = "artifacts"  # Artifact collection


class InjectionMethod(StrEnum):
    """How tokens are injected into workspace."""

    SIDECAR = "sidecar"  # Via sidecar proxy (preferred, ADR-022)
    ENV_VAR = "env_var"  # Direct env var (legacy, less secure)
    FILE = "file"  # Written to file (e.g., git-credentials)


# =============================================================================
# CONFIGURATION VALUE OBJECTS
# =============================================================================


@dataclass(frozen=True)
class ImageManifest:
    """Version manifest from a workspace image (/opt/agentic/version.json).

    Read from the container after creation to capture provenance.
    All fields have defaults so that partial or missing manifests (e.g. from
    older images or failed reads) can still be reconstructed without raising.
    The manifest itself is optional at the workspace level (None when
    unavailable); when present, fields default to empty rather than failing.
    """

    provider: str = ""  # e.g. "claude-cli"
    provider_version: str = ""  # e.g. "1.1.0"
    components: Mapping[str, str] = field(
        default_factory=dict
    )  # e.g. {"claude_cli": "2.1.76", "rtk": "0.34.3"}
    build_commit: str = ""  # Short SHA of the build commit
    built_at: str = ""  # ISO 8601 timestamp
    manifest_digest: str = ""  # Hash of the manifest.yaml used for the build

    def __post_init__(self) -> None:
        # Enforce deep immutability — MappingProxyType prevents mutation.
        # Register pickle/copy support since MappingProxyType is not natively
        # picklable (required for event sourcing aggregate serialization).
        object.__setattr__(self, "components", MappingProxyType(self.components))

    def __deepcopy__(self, _memo: dict[int, object]) -> ImageManifest:
        return ImageManifest(
            provider=self.provider,
            provider_version=self.provider_version,
            components=dict(self.components),
            build_commit=self.build_commit,
            built_at=self.built_at,
            manifest_digest=self.manifest_digest,
        )

    def __copy__(self) -> ImageManifest:
        return self  # frozen — shallow copy is identity

    def __reduce__(self) -> tuple[type, tuple[str, str, dict[str, str], str, str, str]]:
        return (
            self.__class__,
            (
                self.provider,
                self.provider_version,
                dict(self.components),
                self.build_commit,
                self.built_at,
                self.manifest_digest,
            ),
        )


@dataclass(frozen=True)
class SecurityPolicy:
    """Security policy for workspace isolation.

    Defines egress rules, resource limits, and allowed operations.
    """

    # Network egress
    allowed_hosts: tuple[str, ...] = (
        "api.anthropic.com",
        "api.github.com",
        "github.com",
    )
    allow_all_egress: bool = False  # If True, no egress filtering

    # Resource limits
    memory_limit_mb: int = 4096
    cpu_limit_cores: float = 2.0
    # Processes and threads (`--pids-limit`). 256 is agentic-workspace's
    # SecurityConfig default; a phase may request more (okrs-51p.30).
    pids_limit: int = 256
    timeout_seconds: int = 3600  # Max lifetime

    # Filesystem
    read_only_root: bool = True
    allowed_writable_paths: tuple[str, ...] = ("/workspace", "/tmp")

    # Privileges
    no_new_privileges: bool = True
    drop_capabilities: bool = True


@dataclass(frozen=True)
class IsolationConfig:
    """Configuration for creating an isolation environment.

    Contains all settings needed to provision a container/VM/sandbox.
    """

    # Identity
    execution_id: str
    workspace_id: str
    capture_session_id: str | None = None

    # Context (optional)
    workflow_id: str | None = None
    phase_id: str | None = None

    # Backend selection
    backend: IsolationBackendType = IsolationBackendType.DOCKER_HARDENED

    # Image/environment
    image: str = DEFAULT_WORKSPACE_IMAGE
    working_directory: str = "/workspace"

    # Capabilities
    capabilities: tuple[CapabilityType, ...] = (CapabilityType.FILESYSTEM,)

    # Security
    security_policy: SecurityPolicy = field(default_factory=SecurityPolicy)

    # Environment variables (non-sensitive)
    environment: Mapping[str, str] = field(default_factory=dict)

    # Labels for tracking
    labels: Mapping[str, str] = field(default_factory=dict)

    #: Whether the workspace needs a directory for a recipe's hooks (ADR-081 D7):
    #: written from outside, read-only inside, at ``RECIPE_HOOKS_MOUNT``.
    recipe_hooks: bool = False


@dataclass(frozen=True)
class SidecarConfig:
    """Configuration for sidecar proxy.

    The sidecar handles:
    - Token injection into requests (ADR-022)
    - Egress filtering
    - Rate limiting
    - Request/response logging
    """

    # Identity
    workspace_id: str
    execution_id: str

    # Proxy settings
    listen_port: int = 8080
    proxy_image: str = "syn-sidecar-proxy:latest"

    # Token injection targets
    anthropic_endpoint: str = "api.anthropic.com"
    github_endpoint: str = "api.github.com"

    # Rate limiting
    rate_limit_requests_per_minute: int = 100
    rate_limit_tokens_per_minute: int = 100000

    # Egress allowlist
    allowed_hosts: tuple[str, ...] = (
        "api.anthropic.com",
        "api.github.com",
        "github.com",
    )


# =============================================================================
# RESULT VALUE OBJECTS (returned from ports)
# =============================================================================


@dataclass(frozen=True)
class IsolationHandle:
    """Handle to an isolation instance (container/VM/sandbox).

    Returned by IsolationBackendPort.create() and used for subsequent operations.

    Note on paths:
    - workspace_path: Path inside the container (e.g., /workspace)
    - host_workspace_path: Path on the host that is mounted into the container

    The host_workspace_path is used when the agent runs on the host machine
    (like claude-agent-sdk) and needs to access files that will be visible
    inside the container.
    """

    isolation_id: str  # Container ID, VM ID, etc.
    isolation_type: str  # "docker", "firecracker", "e2b", "memory"
    proxy_url: str | None = None  # Sidecar proxy URL if applicable
    workspace_path: str | None = None  # Path to workspace inside isolation
    host_workspace_path: str | None = None  # Path on host mounted into container
    #: The OCI runtime the provider resolved for this container. None when the
    #: backend has no OCI runtime (memory, local) or the provider recorded none.
    runtime: IsolationRuntime | None = None
    #: Where this process writes what the container sees read-only at
    #: ``RECIPE_HOOKS_MOUNT``. None unless ``IsolationConfig.recipe_hooks`` asked
    #: for it and the backend can do it.
    recipe_hooks_dir: str | None = None


@dataclass(frozen=True)
class IsolationRuntime:
    """Which OCI runtime one workspace runs under, as the provider resolved it.

    Read from agentic-workspace's resolver, never derived here: `effective` is
    what the container was launched with, `requested` is what was asked for
    (None = auto). Lane 2 telemetry only - this never reaches an aggregate.
    """

    requested: WorkspaceRuntime | None
    effective: WorkspaceRuntime

    def telemetry(self) -> dict[str, str]:
        """The one payload every sink writes: the log line and the observation."""
        return {
            "runtime_requested": str(self.requested or "auto"),
            "runtime_effective": str(self.effective),
        }


class WorkspaceDeleteFallback(StrEnum):
    """How the provider's fallback delete of the workspace directory went.

    Run only when the host process could not delete the directory alone
    (Docker: files the container wrote under another uid, #1983). `REFUSED`
    means the fallback was not run, because the directory is not one the
    provider created under its base directory.
    """

    DELETED = "deleted"
    FAILED = "failed"
    REFUSED = "refused"
    #: Not a provider outcome: syn records this when the provider reported a
    #: value outside the three above (a contract mismatch), so the row stays
    #: distinct from None, which means only "not attempted / not reported".
    UNRECOGNIZED = "unrecognized"


@dataclass(frozen=True)
class WorkspaceUsage:
    """What one workspace consumed, read once as the isolation was destroyed.

    Returned by IsolationBackendPort.destroy(). The provider measures it at
    teardown - the container's own cgroup v2 counters before it stops, the
    workspace dir's size before it is deleted, the paths the delete could not
    remove - so the counters are cumulative and exact, with no sampler.

    Every field may be None, independently: a read that failed is unknown, not
    zero, and a failed read never fails teardown. Lane 2 telemetry only - this
    never reaches an aggregate.
    """

    cpu_usage_seconds: float | None = None
    cpu_throttled_seconds: float | None = None
    nr_throttled: int | None = None
    memory_peak_bytes: int | None = None
    oom_kills: int | None = None
    #: True when the provider saw an OOM kill from any source: `oom_kills > 0`
    #: or Docker's `State.OOMKilled`. Kept beside the count because Docker can
    #: know of a kill when the cgroup counters could not be read. None is
    #: "not measured", never "not killed"; an exit 137 alone does not set it.
    oom_killed: bool | None = None
    disk_bytes_at_teardown: int | None = None
    #: Paths the workspace-dir delete could not remove. None when the delete
    #: was not observed; () when it was, and removed everything.
    delete_failures: tuple[str, ...] | None = None
    net_rx_bytes: int | None = None
    net_tx_bytes: int | None = None
    #: The fallback delete's outcome. None when the host deleted the directory
    #: alone, or the delete was not observed.
    delete_fallback: WorkspaceDeleteFallback | None = None
    #: The most processes AND threads the workspace held at once (cgroup
    #: `pids.peak`). Threads count, so a parallel test run reaches the limit
    #: long before its process count suggests (#2227).
    pids_peak: int | None = None
    #: The workspace's own pids limit. None when unlimited or unknown.
    pids_limit: int | None = None
    #: Process or thread creations refused because a pids limit was reached
    #: (`pids.events` `max`). Above zero proves a process-count limit refused
    #: work. It does not say WHICH limit: an ancestor cgroup's can apply too,
    #: and a peak that equals `pids_limit` is consistent with this one, not
    #: proof of it.
    #: None (never 0) when the workspace was still saturated at teardown and
    #: its cgroup could not be read.
    pids_limit_hits: int | None = None


@dataclass(frozen=True)
class SidecarHandle:
    """Handle to a running sidecar proxy.

    Returned by SidecarPort.start() and used to stop/manage the sidecar.
    """

    sidecar_id: str  # Container ID
    proxy_url: str  # URL for proxy (e.g., http://localhost:8080)
    started_at: datetime


@dataclass(frozen=True)
class TokenInjectionResult:
    """Result of token injection operation.

    Returned by TokenInjectionPort.inject().
    """

    success: bool
    tokens_injected: tuple[TokenType, ...]
    injection_method: InjectionMethod
    ttl_seconds: int | None = None  # Time until tokens expire
    error_message: str | None = None


@dataclass(frozen=True)
class ExecutionResult:
    """Result of command execution in workspace.

    Returned by IsolationBackendPort.execute().
    """

    exit_code: int
    success: bool
    duration_ms: float
    stdout: str = ""
    stderr: str = ""
    stdout_lines: int = 0
    stderr_lines: int = 0
    timed_out: bool = False

    #: The diagnostic for a command that was KILLED rather than finished,
    #: captured by the backend at the moment it reaped the process and carried
    #: here because the reap removes the container and nothing can be read
    #: afterwards (#1295, #1319). None whenever the command exited normally,
    #: and also whenever a backend has no way to capture one - a double, or the
    #: in-memory adapter - so a reader must treat None as "nothing was
    #: captured" rather than as "it was not killed"; ``exit_code`` remains the
    #: thing that says which.
    signal_death: SignalDeath | None = None


@dataclass(frozen=True)
class Artifact:
    """An artifact collected from workspace.

    Represents a file or output collected for persistence.
    """

    name: str
    path: str  # Path inside workspace
    size_bytes: int
    content_type: str = "application/octet-stream"
    checksum: str | None = None  # SHA-256


@dataclass(frozen=True)
class ArtifactCollectionResult:
    """Result of artifact collection operation."""

    success: bool
    artifacts: tuple[Artifact, ...]
    total_size_bytes: int
    error_message: str | None = None
