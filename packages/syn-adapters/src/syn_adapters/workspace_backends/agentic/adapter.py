"""Agentic workspace adapters - thin wrappers around agentic_isolation.

These adapters implement Syn137's domain ports by delegating to the
agentic_isolation library from agentic-workspace. This keeps Syn137
focused on orchestration and observability, not container management.

See ADR-021: Isolated Workspace Architecture
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import shlex
from collections.abc import Mapping
from typing import TYPE_CHECKING, Final, cast, get_args

from agentic_isolation import (
    AppArmorProfileNotLoadedError,
    CodexSandboxPolicyError,
    DockerDetectionError,
    SecurityConfig,
    WorkspaceDockerProvider,
)
from agentic_isolation.contract import OperationError
from agentic_isolation.providers.base import SupportsOperations
from agentic_isolation.providers.base import Workspace as ProviderWorkspace
from agentic_isolation.providers.capabilities import SupportsFileTransfer, TransferRoot
from agentic_isolation.providers.file_transfer import ReadFilesResult, ReadLimits
from agentic_isolation.providers.operation_spool import OperationFailure

from syn_adapters.diagnostics import capture_signal_death
from syn_adapters.workspace_backends.agentic.adapter_copy import (
    MAX_COLLECTION_BYTES,
    MAX_COLLECTION_ENTRIES,
    MAX_DIRECTORY_DEPTH,
    check_workspace_health,
    copy_files_to_workspace,
)
from syn_adapters.workspace_backends.agentic.cpu_hints import with_cpu_hints
from syn_adapters.workspace_backends.agentic.credential_scrubber import (
    CredentialScrubber,
    scrub_bytes,
)
from syn_adapters.workspace_backends.agentic.credentials import WorkspaceCredentials

# Re-exported for backward compatibility (issue #771 item 7): the canonical
# definition lives in `syn_adapters.workspace_backends.errors` so it can be
# raised/imported without depending on this Docker-specific module. Existing
# `from ...agentic.adapter import WorkspaceProvisionError` call sites keep
# working unchanged.
from syn_adapters.workspace_backends.agentic.runtime_mapping import (
    isolation_runtime_from_metadata,
)
from syn_adapters.workspace_backends.agentic.session_store_env import (
    apply_session_store_env,
    deployment_identity,
    session_store_credential_bindings,
)
from syn_adapters.workspace_backends.agentic.teardown_usage import usage_from_report
from syn_adapters.workspace_backends.backend_kit import BackendKit
from syn_adapters.workspace_backends.errors import (
    TeardownFailure,
    WorkspaceProvisionError,
    WorkspaceTeardownError,
)
from syn_adapters.workspace_backends.exec_status_lost import (
    diagnose_lost_status,
    status_was_lost,
    workspace_container_name,
)
from syn_adapters.workspace_backends.host_labels import host_labels
from syn_adapters.workspace_backends.host_security import host_security_failure
from syn_adapters.workspace_backends.recipe_hooks_dir import RecipeHooksDir
from syn_domain.contexts.orchestration import (
    FileRefusal,
    FilesRefusedError,
)
from syn_shared.env_constants import (
    ENV_SYN_AGENT_NETWORK,
    ENV_SYN_WORKSPACE_CONTAINER_DIR,
    ENV_SYN_WORKSPACE_HOST_DIR,
)
from syn_shared.settings import get_settings
from syn_shared.settings.workspace_images import DEFAULT_WORKSPACE_IMAGE
from syn_shared.workspace_paths import WORKSPACE_TMPDIR

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from agentic_isolation import AgenticWorkspace
    from agentic_isolation.contract import FinalizationOutcome
    from agentic_isolation.providers.base import CredentialResolver, Workspace, WorkspaceProvider

    from syn_domain.contexts.orchestration import (
        WorkspaceCredentialPolicy,
    )
    from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
        ExecutionResult,
        IsolationConfig,
        IsolationHandle,
        WorkspaceUsage,
    )
    from syn_shared.settings.session_store import SessionStoreSettings

logger = logging.getLogger(__name__)

__all__ = ["AgenticIsolationAdapter", "WorkspaceProvisionError"]


#: Where `just` and anything else that writes-then-executes a temp file can do
#: so. `/tmp` is mounted `noexec` by the isolation layer
#: (agentic_isolation/config.py: `--tmpfs=/tmp:rw,noexec,nosuid,size=256m`),
#: alongside `/spool` and `/var/agentic`. That is deliberate hardening and is
#: not something to weaken for a build tool.
#:
#: The consequence was severe and silent: `just` writes a shebang recipe to a
#: temp file and executes it, so EVERY shebang recipe failed with
#: `Permission denied (os error 13)` - including `qa-ci`, which is the gate the
#: verify phase is instructed to run. A phase could spend an hour of model time
#: and then be unable to certify its own work (#1042).
#:
#: Verified inside a running workspace:
#:
#:     $ just shebang-recipe
#:     error: ... execution error: Permission denied (os error 13)
#:     $ TMPDIR=/workspace/.tmp just shebang-recipe
#:     SHEBANG_RAN_OK
#:
#: `/workspace` is writable and executable; `/var/tmp` and `/dev/shm` are not.
_EXECUTABLE_TMPDIR = str(WORKSPACE_TMPDIR)

#: Where tool caches go instead of `$HOME`.
#:
#: WHY (issue #1133). The workspace mounts `/home/agent` as a 128 MB tmpfs
#: (`agentic_isolation/config.py`), and that is `$HOME` - where uv, ruff, npm
#: and node all cache by default. A real verify phase died there:
#:
#:   the workspace's 128 MiB /home/agent tmpfs ran out of space
#:   error: recipe `lint` failed on line 932 with exit code 1
#:
#: `/workspace` is on the container filesystem, which had 157 GB free on the
#: same host. A prompt-level `export` cannot fix this reliably: it lasts for
#: one shell, and the command that fills the disk is usually a dependency
#: install the agent runs before the command carrying the export.
_WORKSPACE_CACHE_ENV: Final[dict[str, str]] = {
    "XDG_CACHE_HOME": "/workspace/.cache",
    "UV_CACHE_DIR": "/workspace/.cache/uv",
    "npm_config_cache": "/workspace/.cache/npm",
    # pnpm's content-addressable store, where a dependency seed (#1714) is
    # copied. Unset, pnpm puts it under $HOME (~/.local/share/pnpm/store),
    # which is the 128 MB tmpfs above, and this repository's store is 1.2 GB.
    # pnpm 11+ reads only the `pnpm_config_` spelling (12.10.1 verified:
    # `npm_config_store_dir` is ignored); older pnpm reads only `npm_config_`.
    "pnpm_config_store_dir": "/workspace/.cache/pnpm",
    "npm_config_store_dir": "/workspace/.cache/pnpm",
}


#: Reaps still running after the provision that started them was cancelled.
_PENDING_REAPS: set[asyncio.Task[None]] = set()


def _with_executable_tmpdir(environment: Mapping[str, str]) -> dict[str, str]:
    """Point TMPDIR and the tool caches somewhere with room, unless told otherwise.

    A caller-supplied value always wins: these are defaults for the common
    case, not policy. Nothing is created here: this function only builds a
    dict. The caches are created by the tools that use them (`uv`, `npm`), but
    TMPDIR is NOT - `create` makes it, see `_ensure_tmpdir`.
    """
    resolved = dict(environment)
    for key, value in ({"TMPDIR": _EXECUTABLE_TMPDIR} | _WORKSPACE_CACHE_ENV).items():
        if not resolved.get(key):
            resolved[key] = value
    return resolved


def _container_labels(config: IsolationConfig) -> dict[str, str]:
    """Docker labels that let an operator count live containers by owner.

    A workspace provisioned outside a phase has no phase, so it gets no
    `syn.phase_id` label rather than an empty one: `--filter label=syn.phase_id`
    must match only containers that really belong to a phase.
    """
    labels = {
        "syn.execution_id": config.execution_id,
        "syn.workspace_id": config.workspace_id,
        **host_labels(),
    }
    if config.phase_id:
        labels["syn.phase_id"] = config.phase_id
    return labels


class AgenticIsolationAdapter:
    """Implements IsolationBackendPort using agentic_isolation.

    This adapter delegates container lifecycle management to the
    WorkspaceDockerProvider from agentic-workspace.

    Usage:
        adapter = AgenticIsolationAdapter()
        handle = await adapter.create(config)
        result = await adapter.execute(handle, ["python", "script.py"])
        await adapter.destroy(handle)
    """

    def __init__(
        self,
        *,
        default_image: str = DEFAULT_WORKSPACE_IMAGE,
        security: SecurityConfig | None = None,
        workspace_container_dir: str | None = None,
        workspace_host_dir: str | None = None,
        session_store: SessionStoreSettings | None = None,
        capture_source_instance_id: str | None = None,
        kit: BackendKit | None = None,
        provider: Callable[[CredentialResolver], WorkspaceProvider] | None = None,
    ) -> None:
        """Initialize the adapter.

        Args:
            default_image: Default Docker image for workspaces
            security: Security configuration (defaults to production)
            workspace_container_dir: Path inside orchestrator container (for file I/O)
            workspace_host_dir: Path on Docker host (for volume mounts)
            session_store: Central session-store settings. Defaults to
                ``get_settings().session_store``, which is DISABLED unless
                ``SYN_SESSION_STORE_URL`` is configured.
            kit: The backend's composition point (#1914). When given it owns the
                image, capture and credential policy, and ``default_image`` /
                ``capture_source_instance_id`` must be left at their defaults.
                Omitted, it is the Docker kit built from those two arguments
                under ``HostCredentials`` - the behaviour before the kit existed.
            provider: Builds the workspace provider from the credential
                resolver it must resolve every binding through (#1912). Taken
                as a builder, not an instance, because the resolver is this
                adapter's: a provider built without it refuses every launch
                credential. Omitted, it is the Docker provider.

        When running inside a container, both paths are needed:
        - container_dir: where this process writes files (/workspaces)
        - host_dir: what Docker uses for -v mount (host absolute path)

        Uses env vars SYN_WORKSPACE_CONTAINER_DIR and SYN_WORKSPACE_HOST_DIR if not set.
        """

        if kit is None:
            kit = BackendKit(
                default_image=default_image,
                capture_source_instance_id=capture_source_instance_id,
            )
        elif default_image != DEFAULT_WORKSPACE_IMAGE or capture_source_instance_id is not None:
            msg = "pass the image and capture source on the BackendKit, not beside it"
            raise ValueError(msg)
        self._kit = kit
        default_image = kit.default_image
        self._security = security or SecurityConfig.production()

        # Central session store (SeshMagic). Resolved from the settings object
        # rather than os.environ so the credential stays a SecretStr all the way
        # to the point of injection. Disabled by default — see
        # `session_store_env.build_session_store_env`.
        if session_store is None:
            from syn_shared.settings import get_settings

            session_store = get_settings().session_store
        if not kit.credential_policy.supplies_credentials:
            # The session-store write token is a host credential, and the URL
            # alone would point a credential-free workspace at the host's store.
            session_store = session_store.model_copy(
                update={"url": None, "auth_token": None, "read_token": None}
            )
        self._session_store = session_store

        # Get paths from env or args
        container_dir = workspace_container_dir or os.environ.get(
            ENV_SYN_WORKSPACE_CONTAINER_DIR, "/workspaces"
        )
        host_dir = workspace_host_dir or os.environ.get(ENV_SYN_WORKSPACE_HOST_DIR)

        self._container_base_dir = container_dir
        self._host_base_dir = host_dir  # May be None if same as container dir

        # ISS-43: Use agent-net so containers can reach the shared Envoy proxy
        # but cannot reach the internet directly.
        agent_network = os.environ.get(ENV_SYN_AGENT_NETWORK, "agent-net")

        #: Shared with the event stream, which binds launch-scoped credentials
        #: (the platform grant) through it.
        self.credentials = WorkspaceCredentials(session_store)
        self._provider: WorkspaceProvider = (
            provider(self.credentials)
            if provider is not None
            else WorkspaceDockerProvider(
                default_image=default_image,
                security=self._security,
                workspace_base_dir=container_dir,
                workspace_host_dir=host_dir,  # For Docker volume mounts
                default_network=agent_network,
                credentials=self.credentials,
            )
        )
        self._workspaces: dict[str, AgenticWorkspace] = {}
        self._recipe_hooks: dict[str, RecipeHooksDir] = {}

    @property
    def credential_policy(self) -> WorkspaceCredentialPolicy:
        """The policy this adapter's kit was built with (#1914)."""
        return self._kit.credential_policy

    @property
    def shares_host_kernel(self) -> bool:
        """Whether this backend's processes run on this host's kernel (#1912)."""
        return self._kit.shares_host_kernel

    @property
    def operations(self) -> SupportsOperations:
        """The provider's operation contract, which the event stream launches through.

        Raises WorkspaceProvisionError for a provider without one, so an agent
        cannot launch on it, and saying so beats an AttributeError mid-launch.
        """
        if not isinstance(self._provider, SupportsOperations):
            msg = (
                f"The {self._kit.isolation_type} workspace backend cannot launch agent "
                "operations yet: its agentic-workspace provider does not implement "
                "SupportsOperations."
            )
            raise WorkspaceProvisionError(msg)
        return self._provider

    def workspace(self, isolation_id: str) -> Workspace | None:
        """The live provider workspace behind a handle, or None once destroyed."""
        return self._workspaces.get(isolation_id)  # type: ignore[return-value]  # Workspace vs AgenticWorkspace adapter boundary

    @staticmethod
    def is_available() -> bool:
        """Check if Docker is available."""
        return WorkspaceDockerProvider.is_available()

    def _build_environment(self, config: IsolationConfig) -> dict[str, str]:
        """Build the container environment, including the session-store block."""
        # Remote export remains optional. Controlled workflow launches add the
        # local provider and durable mount after this host-owned contract is built.
        # Caller-supplied capture settings never override configured credentials.
        return apply_session_store_env(
            with_cpu_hints(
                _with_executable_tmpdir(config.environment or {}),
                config.security_policy.cpu_limit_cores,
            ),
            self._session_store,
            execution_id=config.execution_id,
            workspace_id=config.workspace_id,
            workflow_id=config.workflow_id,
            phase_id=config.phase_id,
            # Which Syn137 deployment produced this session. Without it every
            # workspace across dev, beta and prod is indistinguishable in the
            # corpus: the envelope's own origin.environment is the runtime
            # CLASS, which is the same value for all of them.
            deployment=self._deployment_identity(),  # honours the operator override
        )

    def _deployment_identity(self) -> str:
        """``syntropic137__<app_environment>``, or the operator's override.

        Imported locally, matching how session-store settings are resolved above:
        syn_shared settings resolve 1Password at first construction, so importing
        at module scope would make that a side effect of importing the adapter.

        Reads the override off `self._session_store` - the SAME settings object
        `build_expectations` is handed - so the injected value and the expected
        value cannot disagree.
        """
        from syn_shared.settings import get_settings

        return deployment_identity(
            str(get_settings().app_environment),
            self._session_store.display_deployment,
        )

    async def create(self, config: IsolationConfig) -> IsolationHandle:
        """Create an isolated workspace container.

        Args:
            config: Isolation configuration from Syn137 domain

        Returns:
            IsolationHandle for subsequent operations
        """
        from agentic_isolation import ResourceLimits, WorkspaceConfig

        from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
            IsolationHandle,
        )

        self._kit.require_fits(
            config.security_policy.cpu_limit_cores,
            config.security_policy.memory_limit_mb,
            config.security_policy.pids_limit,
        )
        environment = self._build_environment(config)
        capture_mounts = self._kit.capture_mounts(config, environment)

        # Map Syn137 config to agentic_isolation config
        # ISS-43: Network is set on the provider (default_network in __init__),
        # not on WorkspaceConfig. Containers join agent-net to reach the shared
        # Envoy proxy but cannot reach the internet directly.
        #
        # The session-store write token is NOT in `environment`: it is a
        # credential binding the provider resolves at launch through the
        # `WorkspaceCredentials` it was constructed with, and delivers into
        # the workload environment only - never argv, labels or logs.

        # Supply-chain gate: verify the cosign signature of the exact image
        # reference we are about to run, before any container exists. Raises
        # ImageVerificationError (a WorkspaceProvisionError) on failure, so an
        # unverified image never reaches the provider.
        #
        # The RETURN VALUE is what runs, not `image`. For a digest-pinned
        # registry reference they are the same string; for an explicitly
        # permitted local image the return value is that image's immutable
        # local image ID, so Docker cannot pull or retag something else in
        # between. See image_verification for the full policy.
        image = await self._kit.resolve_image(config.image)

        # Only where a mount of this host's directories means something. Elsewhere the
        # handle has none, and who needs one refuses.
        #
        # From here on it goes only with a teardown that has succeeded. A container that
        # could not be made or removed may still have it mounted.
        hooks = (
            RecipeHooksDir.make(config.workspace_id, self._container_base_dir, self._host_base_dir)
            if config.recipe_hooks and self._kit.shares_host_kernel
            else None
        )

        ws_config = WorkspaceConfig(
            provider=self._kit.isolation_type,
            image=image,
            working_dir="/workspace",
            environment=environment,
            credentials=session_store_credential_bindings(self._session_store),
            mounts=[*capture_mounts, *([hooks.mount] if hooks else [])],
            labels=_container_labels(config),
            # The provider-level policy (image-derived runtime, AppArmor,
            # seccomp) with only this phase's pids limit replaced
            # (okrs-51p.30). syn137 owns the default, so it is always passed.
            security=dataclasses.replace(
                self._security, pids_limit=config.security_policy.pids_limit
            ),
            limits=ResourceLimits(
                cpu=f"{config.security_policy.cpu_limit_cores:g}",
                memory=f"{config.security_policy.memory_limit_mb}m",
            ),
        )

        # Create workspace via provider — wrap so docker/network failures surface
        # with execution context all the way to the CLI (was "Unknown error").
        try:
            workspace_obj = await self._provider.create(ws_config)
        except (
            AppArmorProfileNotLoadedError,
            CodexSandboxPolicyError,
            DockerDetectionError,
        ) as exc:
            raise host_security_failure(exc, config.execution_id) from exc
        except Exception as exc:
            logger.exception(
                "Workspace provisioning failed (execution=%s, workspace=%s)",
                config.execution_id,
                config.workspace_id,
            )
            raise WorkspaceProvisionError(
                f"Workspace provisioning failed for execution {config.execution_id}: {exc}"
            ) from exc

        if hooks is not None:
            hooks = hooks.linked_from(workspace_obj.metadata.get("workspace_dir", ""))
        await self._ensure_tmpdir(workspace_obj, environment, config.execution_id, hooks)

        # Store for later operations
        self._workspaces[workspace_obj.id] = workspace_obj  # type: ignore[arg-type]  # Workspace vs AgenticWorkspace adapter boundary
        if hooks is not None:
            self._recipe_hooks[workspace_obj.id] = hooks

        logger.info(
            "Created workspace (id=%s, execution=%s)",
            workspace_obj.id,
            config.execution_id,
        )

        return IsolationHandle(
            isolation_id=workspace_obj.id,
            isolation_type=self._kit.isolation_type,
            proxy_url=None,
            workspace_path="/workspace",
            host_workspace_path=workspace_obj.metadata.get("workspace_dir", ""),
            runtime=isolation_runtime_from_metadata(workspace_obj.metadata),
            recipe_hooks_dir=str(hooks.here) if hooks is not None else None,
        )

    async def _ensure_tmpdir(
        self,
        workspace: object,
        environment: Mapping[str, str],
        execution_id: str,
        hooks: RecipeHooksDir | None,
    ) -> None:
        """Create the workspace's TMPDIR before anything runs in it (PC-120).

        A TMPDIR that does not exist is not a harmless default. Codex's
        linux-sandbox canonicalizes it and PANICS (exit 101):

            failed to resolve synthetic mount registry temp directory
            /workspace/.tmp: No such file or directory (os error 2)

        so a codex phase's sandbox probe refused the workspace. It went
        unnoticed because `skills add` happens to create `$TMPDIR`, and every
        codex phase but the eval verifier declared skills: a phase with none
        failed 5 of 6 runs. Whoever chooses the directory makes it exist, rather
        than relying on an unrelated step to create it first. A failure here is
        a provisioning failure: a workspace whose TMPDIR cannot be made would
        fail later, with a far worse message.
        """
        # Hooks have theirs, whatever the agent's is. Each once, in this order.
        for_hooks = _EXECUTABLE_TMPDIR if hooks is not None else None
        wanted = tuple(dict.fromkeys(d for d in (environment.get("TMPDIR"), for_hooks) if d))
        if not wanted:
            return
        # The container exists and no caller holds a handle to it yet, so
        # nobody else can reap it: every way out of here but success - a
        # failed mkdir, a provider error, a cancelled provision - destroys it.
        try:
            result = await self._provider.execute(
                workspace,  # type: ignore[arg-type]  # Workspace vs AgenticWorkspace adapter boundary
                shlex.join(["mkdir", "-p", *wanted]),
            )
        except BaseException:
            await self._reap_unregistered(workspace, execution_id, hooks)
            raise
        if result.exit_code != 0:
            await self._reap_unregistered(workspace, execution_id, hooks)
            raise WorkspaceProvisionError(
                f"Workspace provisioning failed for execution {execution_id}: "
                f"could not create TMPDIR {' '.join(wanted)} (exit {result.exit_code}): "
                f"{(result.stderr or result.stdout or '').strip()[:300] or 'no output'}"
            )

    async def _reap_unregistered(
        self, workspace: object, execution_id: str, hooks: RecipeHooksDir | None = None
    ) -> None:
        """Destroy a container no handle was returned for, whatever happens meanwhile.

        Shielded: a second cancellation (the provision being torn down while
        it reaps) must not stop the reap, or the container leaks exactly as if
        there had been no reap. A reap that itself fails is logged, not raised,
        so the caller's original error is the one that propagates.

        Its recipe's hooks go only once the container is gone, and in the same
        task: a caller that is cancelled again must not remove them earlier.
        """
        provider = self._provider

        async def reap_and_log() -> None:
            # Logged inside the task: a second cancellation can return the
            # caller before the reap finishes, and nothing would see its error.
            try:
                report = await provider.teardown(target=workspace)  # type: ignore[arg-type]  # Workspace vs AgenticWorkspace adapter boundary
                failure = _teardown_failure(report.finalization)
            except Exception:
                logger.exception(
                    "Could not destroy workspace for execution %s after a failed provision",
                    execution_id,
                )
                return
            if failure is not None:
                logger.error(
                    "Workspace reap %s for execution %s after a failed provision "
                    "(stage=%s, %s): %s",
                    failure.state,
                    execution_id,
                    failure.stage,
                    failure.kind,
                    failure.message,
                )
            elif hooks is not None:
                await asyncio.to_thread(hooks.remove)

        reap = asyncio.create_task(reap_and_log())
        # The event loop holds tasks weakly: keep the reap alive even when the
        # cancellation below returns before it finishes.
        _PENDING_REAPS.add(reap)
        reap.add_done_callback(_PENDING_REAPS.discard)
        # The shielded reap keeps running if this await is cancelled; the
        # cancellation is the caller's and propagates.
        await asyncio.shield(reap)

    async def destroy(self, handle: IsolationHandle) -> WorkspaceUsage | None:
        """Destroy an isolated workspace.

        Args:
            handle: Handle from create()

        Returns:
            What the workspace consumed, from the provider's teardown report,
            or None when the provider reported nothing.

        Raises:
            WorkspaceTeardownError: the teardown failed, was retained or
                raised. The handle stays registered, so destroying it again
                reaches the provider again rather than "not found".
        """
        workspace = self._workspaces.get(handle.isolation_id)
        if workspace is None:
            logger.warning("Workspace not found: %s", handle.isolation_id)
            return None

        logger.info("Destroying workspace (id=%s)", handle.isolation_id)
        try:
            report = await self._provider.teardown(target=workspace)  # type: ignore[arg-type]  # Workspace vs AgenticWorkspace adapter boundary
        except Exception as e:
            failure = TeardownFailure(
                state="error",
                kind=e.error.kind if isinstance(e, OperationFailure) else type(e).__name__,
                message=str(e) or type(e).__name__,
            )
            raise WorkspaceTeardownError(failure) from e
        usage = usage_from_report(report.usage)
        failure = _teardown_failure(report.finalization)
        if failure is not None:
            # What remains depends on the stage: a `while_running` failure
            # leaves the container itself, `before_delete` its directory.
            logger.error(
                "Workspace teardown %s (id=%s, stage=%s, %s): %s",
                failure.state,
                handle.isolation_id,
                failure.stage,
                failure.kind,
                failure.message,
            )
            raise WorkspaceTeardownError(failure, usage)
        self._workspaces.pop(handle.isolation_id, None)
        hooks = self._recipe_hooks.pop(handle.isolation_id, None)
        if hooks is not None:
            await asyncio.to_thread(hooks.remove)
        return usage

    async def execute(
        self,
        handle: IsolationHandle,
        command: list[str],
        *,
        timeout_seconds: int | None = None,
        working_directory: str | None = None,
        environment: dict[str, str] | None = None,
    ) -> ExecutionResult:
        """Execute command in workspace.

        Args:
            handle: Handle from create()
            command: Command to execute
            timeout_seconds: Max execution time
            working_directory: Working directory override
            environment: Additional environment variables

        Returns:
            ExecutionResult with exit code, stdout, stderr
        """
        from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
            ExecutionResult,
        )

        workspace = self._workspaces.get(handle.isolation_id)
        if workspace is None:
            return ExecutionResult(
                exit_code=1,
                success=False,
                duration_ms=0.0,
                stderr="Workspace not found",
            )

        # QUOTED join, not a bare one. The provider hands the result to
        # `sh -c`, so every element has to survive as its own argument.
        #
        # `" ".join(...)` silently reassociated them. ["sh", "-c", "test -e X"]
        # became `sh -c test -e X`, which runs `test` with NO operands and
        # therefore always exits 1. The staged-codex-credential check in
        # setup_phase.py is exactly that shape: it reads "credential gone" on
        # every run and its fail-closed branch could never execute. Proven in a
        # container - `sh -c test -e /tmp/exists` exits 1 for a file that
        # exists, `sh -c 'test -e /tmp/exists'` exits 0.
        #
        # shlex.join is identical for simple argv (no metacharacters, nothing
        # to quote) and only differs where the old behaviour was wrong.
        cmd_str = shlex.join(command)

        result = await self._provider.execute(
            workspace,  # type: ignore[arg-type]  # Workspace vs AgenticWorkspace adapter boundary
            cmd_str,
            timeout=float(timeout_seconds) if timeout_seconds else None,
            cwd=working_directory,
            env=environment,
        )

        # THE MOMENT OF DEATH, and the only one there is. Every short command
        # the platform runs in a workspace arrives here - the unpushed-work
        # gate's `git rev-parse`, the `find` over /workspace/repos, the
        # secret-injection setup script - and all three have been lost to a
        # bare `-11` (#1295). Captured HERE rather than by any caller because
        # the reap removes the container moments later and no caller runs
        # before it (#1319).
        signal_death = await capture_signal_death(
            command, result.exit_code, host_kernel=self._kit.shares_host_kernel
        )
        if signal_death is not None:
            logger.error(
                "Command in workspace %s died on a signal:\n%s",
                handle.isolation_id,
                signal_death.describe(),
            )
        # No status AND no output is not an answer, and passed on as-is it
        # reached the operator as "failed ... and printed nothing". Say what
        # the container was doing and whether the deadline had already passed,
        # here, while the container still exists to be asked.
        stderr = result.stderr
        if status_was_lost(result):
            stderr = await diagnose_lost_status(
                workspace_container_name(handle.isolation_id),
                duration_ms=result.duration_ms,
                timeout_seconds=float(timeout_seconds) if timeout_seconds else None,
            )
            logger.error("Command in workspace %s: %s", handle.isolation_id, stderr)
        return ExecutionResult(
            exit_code=result.exit_code,
            success=result.success,
            duration_ms=result.duration_ms,
            stdout=result.stdout,
            stderr=stderr,
            timed_out=result.timed_out,
            signal_death=signal_death,
        )

    async def health_check(self, handle: IsolationHandle) -> bool:
        """Check if workspace is healthy."""
        return check_workspace_health(self._workspaces, handle)

    async def copy_to(
        self,
        handle: IsolationHandle,
        files: list[tuple[str, bytes]],
        base_path: str = "/workspace",
    ) -> None:
        """Copy files into workspace."""
        await copy_files_to_workspace(self._workspaces, self._provider, handle, files, base_path)

    async def copy_from(
        self,
        handle: IsolationHandle,
        patterns: list[str],
        base_path: str = "/workspace",
    ) -> list[tuple[str, bytes]]:
        """Copy files from workspace, read by the provider's bounded file transfer.

        Every root of every backend, Docker's `/workspace` included (#1913):
        the provider walks and reads inside the workspace, refusing links,
        special files and anything past `collection_read_limits()`, and names
        each refusal. The host bind mount could only log what it skipped, so
        a refusal there was a file that silently went missing.

        Raises `FilesRefusedError` when anything asked for was refused; the
        caller decides what a refusal means, never this adapter.

        Every workspace holds the session-store token, and only this adapter
        knows it, so a file the workload wrote leaves with it replaced (#1927).
        """
        files, refused = await self._read_through_provider(handle, patterns, base_path)
        scrubber = CredentialScrubber(self.credentials.withheld(()))
        scrubbed = tuple((path, scrub_bytes(scrubber, content)) for path, content in files)
        if refused:
            raise FilesRefusedError(scrubbed, refused)
        return list(scrubbed)

    async def _read_through_provider(
        self, handle: IsolationHandle, patterns: list[str], base_path: str
    ) -> tuple[tuple[tuple[str, bytes], ...], tuple[FileRefusal, ...]]:
        """The files the provider read, and what it refused, by path and reason."""
        workspace = self._workspaces.get(handle.isolation_id)
        if not isinstance(workspace, ProviderWorkspace):
            raise RuntimeError(f"Workspace not found: {handle.isolation_id}")
        if not isinstance(self._provider, SupportsFileTransfer):
            msg = f"the {self._kit.isolation_type} provider cannot transfer files"
            raise TypeError(msg)
        if base_path not in get_args(TransferRoot):
            msg = f"cannot read files from {base_path!r}: not a transfer root"
            raise ValueError(msg)
        root = cast("TransferRoot", base_path)
        result: ReadFilesResult = await self._provider.read_files(
            workspace, patterns, base_path=root, limits=collection_read_limits()
        )
        refused = tuple(FileRefusal(path=r.path, reason=r.reason) for r in result.refused)
        return result.files, refused


def collection_read_limits() -> ReadLimits:
    """The budget for one read, chosen to match what the host-mount read allowed.

    The same per-file cap as artifact storage, and the same collection-wide
    bytes, entries and depth the bind-mount walk was bounded by, so moving
    Docker onto the provider read does not move where a collection is cut off.
    """
    return ReadLimits(
        max_total_bytes=MAX_COLLECTION_BYTES,
        max_file_bytes=get_settings().storage.max_file_size_bytes,
        max_entries=MAX_COLLECTION_ENTRIES,
        max_depth=MAX_DIRECTORY_DEPTH,
    )


def _teardown_failure(outcome: FinalizationOutcome) -> TeardownFailure | None:
    """The provider's non-completed finalization in Syntropic137's terms; None when completed."""
    if outcome.state == "completed":
        return None
    error = outcome.error
    return TeardownFailure(
        state=outcome.state,
        kind=error.kind if isinstance(error, OperationError) else "unknown",
        message=error.message if isinstance(error, OperationError) else "no error reported",
        stage=outcome.stage if isinstance(outcome.stage, str) else None,
    )
