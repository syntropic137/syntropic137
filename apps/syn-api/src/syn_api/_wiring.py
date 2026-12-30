"""Internal composition root - wires adapters to domain handlers.

Consolidates the duplicated factory-call patterns from CLI and dashboard
into a single location. All v1 module functions use these helpers to
obtain properly-configured domain handlers and projections.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import asyncpg

    from syn_adapters.control import ExecutionController
    from syn_adapters.control.ports import SignalQueuePort
    from syn_adapters.conversations.minio import MinioConversationStorage
    from syn_adapters.events.store import AgentEventStore
    from syn_adapters.platform_access import PlatformTokenService
    from syn_adapters.projections.realtime import RealTimeProjection
    from syn_adapters.storage.claude_plugin_storage.memory import InMemoryClaudePluginStorage
    from syn_adapters.storage.claude_plugin_storage.minio import MinioClaudePluginStorage
    from syn_adapters.storage.repositories import RepositoryAdapter
    from syn_adapters.storage.skill_storage.memory import InMemorySkillStorage
    from syn_adapters.storage.skill_storage.minio import MinioSkillStorage
    from syn_adapters.subscriptions.coordinator_service import CoordinatorSubscriptionService
    from syn_adapters.workspace_backends.service.workspace_service import WorkspaceServiceConfig
    from syn_api.services.claude_plugin_materializer import ClaudePluginMaterializer
    from syn_api.services.claude_plugin_resolution_service import ClaudePluginResolutionService
    from syn_api.services.skill_materializer import SkillMaterializer
    from syn_api.services.skill_resolution_service import SkillResolutionService
    from syn_domain.contexts.agent_sessions import ConversationLogReader
    from syn_domain.contexts.agent_sessions.ports.SessionObservationPort import (
        SessionObservationPort,
    )
    from syn_domain.contexts.github.ports import PullRequestDraftPort
    from syn_domain.contexts.github.services import WebhookHealthTracker
    from syn_domain.contexts.github.slices.dispatch_triggered_workflow.projection import (
        _BudgetChecker,
        _ExecutionService,
    )
    from syn_domain.contexts.github.slices.event_pipeline.dedup_port import DedupPort
    from syn_domain.contexts.github.slices.event_pipeline.pending_sha_port import PendingSHAStore
    from syn_domain.contexts.github.slices.event_pipeline.pipeline import EventPipeline
    from syn_domain.contexts.orchestration.domain.aggregate_claude_plugin_registration.ClaudePluginRegistrationAggregate import (
        ClaudePluginRegistrationAggregate,
    )
    from syn_domain.contexts.orchestration.domain.aggregate_global_claude_plugin_registry.GlobalClaudePluginRegistryAggregate import (
        GlobalClaudePluginRegistryAggregate,
    )
    from syn_domain.contexts.orchestration.ports import ExecutionRunQueue
    from syn_domain.contexts.orchestration.slices.list_claude_plugins import (
        ListClaudePluginsHandler,
    )
    from syn_domain.contexts.orchestration.slices.manage_global_claude_plugins import (
        AddGlobalClaudePluginHandler,
        GlobalClaudePluginsProjection,
        ListGlobalClaudePluginsHandler,
        RemoveGlobalClaudePluginHandler,
    )
    from syn_domain.contexts.orchestration.slices.register_claude_plugin import (
        RegisterClaudePluginHandler,
    )
    from syn_domain.contexts.orchestration.slices.register_claude_plugin.projection import (
        ClaudePluginLockProjection,
    )
    from syn_domain.contexts.orchestration.slices.register_skill import RegisterSkillHandler
    from syn_domain.contexts.orchestration.slices.register_skill.projection import (
        SkillLockProjection,
    )
    from syn_domain.contexts.orchestration.slices.show_claude_plugin import (
        ShowClaudePluginHandler,
    )
    from syn_shared.settings.config import Settings
    from syn_shared.settings.github import GitHubAppSettings

from syn_adapters.conversations import StoredConversationLogReader, get_conversation_storage
from syn_adapters.events import get_event_store
from syn_adapters.projections.manager import ProjectionManager, get_projection_manager
from syn_adapters.projections.session_timeline_memory import get_in_memory_session_timeline

# Re-exported, not defined here: joining the event publisher to the projection
# manager needs neither half of this app, and the artifact backfill migration
# calls it too (#1215). Routes keep importing it from the composition root.
from syn_adapters.projections.sync import (
    sync_published_events_to_projections as sync_published_events_to_projections,
)
from syn_adapters.session_store import HttpSessionStore, StoredTranscriptUsageReader
from syn_adapters.storage import (
    connect_event_store,
    disconnect_event_store,
    get_artifact_repository,
    get_event_publisher,
    get_event_store_client,
    get_session_repository,
    get_workflow_repository,
)
from syn_adapters.storage.artifact_storage import get_artifact_storage
from syn_adapters.storage.repositories import (
    get_eval_repository,
    get_execution_event_stream,
    get_execution_request_repository,
    get_trigger_repository,
    get_workflow_execution_repository,
)
from syn_adapters.workspace_backends.service import WorkspaceBackend, WorkspaceService
from syn_api._wiring_admission import (
    BackgroundWorkflowDispatcher,
    admitted_launch_eval,
    get_admission_gate,
    get_execution_budget,
)
from syn_api._wiring_agent_command import _build_agent_command, _build_workspace_prompt
from syn_api._wiring_import_ledger import get_import_ledger
from syn_api._wiring_launch import _build_resume_handler, get_execute_workflow_handler
from syn_api._wiring_signal import _NullSignalQueueAdapter
from syn_api._wiring_workspace_memory import get_workspace_memory_ledger, ledger_applies
from syn_api.services.recipe_tools import require_servable_recipes, usable_recipe_tools
from syn_api.services.skill_preflight import require_resolvable_skills
from syn_domain.contexts.artifacts import ArtifactQueryService
from syn_domain.contexts.orchestration import WorkflowExecutionProcessor
from syn_shared import settings as shared_settings
from syn_shared.env_constants import (
    ENV_CLAUDE_CODE_ENABLE_TELEMETRY,
    ENV_OTEL_EXPORTER_OTLP_ENDPOINT,
)


async def ensure_connected() -> None:
    """Ensure the event store connection is established."""
    await connect_event_store()


async def disconnect() -> None:
    """Gracefully disconnect from the event store."""
    await disconnect_event_store()


def get_projection_mgr() -> ProjectionManager:
    """Return the singleton ProjectionManager."""
    return get_projection_manager()


async def get_artifact_query() -> ArtifactQueryService:
    """The artifact read service, on its own.

    Narrower than `get_execution_processor()` on purpose: a caller that only
    needs to READ artifacts - resolving a resume's inheritance before admitting it,
    for instance - should not drag the execution processor and therefore the
    observability event store into a request that writes nothing through them.
    It does need object storage: binary files (#990) and large text (#2042)
    are there and not in the read model, and without it a resume of a phase
    that produced one is refused as if its artifacts were gone.
    """
    return ArtifactQueryService(
        get_projection_manager().artifact_list, content_storage=await get_artifact_storage()
    )


def _build_session_store(settings: Settings) -> HttpSessionStore | None:
    """The read side of the session store, or None when it is not configured.

    Returns None rather than raising: the store is opt-in, and a deployment
    without one simply imports no delegate cost. Failing startup over an
    optional telemetry source would trade a partial cost figure for no platform
    at all.
    """
    store = settings.session_store
    if not store.is_enabled or not store.url:
        return None

    # The READ token: this client only ever fetches. Handing it the write
    # token yields 401 on every fetch against a store that scopes the two
    # separately, and a 401 is classified as transient - so every delegate
    # would retry forever and none would ever be priced.
    read_token = store.effective_read_token
    token = read_token.get_secret_value() if read_token else None
    return HttpSessionStore(base_url=store.url, auth_token=token)


def _build_workspace_telemetry_env() -> dict[str, str]:
    """Build OTel env vars to inject into workspace containers.

    When collector_url is configured, enables Claude Code's OTLP export so
    token/cost metrics and API-level events flow through the two-channel
    observability pipeline (plugin hooks + OTel). See ADR-056.

    Returns empty dict if collector_url is not set; OTel silently no-ops
    inside the container (CLAUDE_CODE_ENABLE_TELEMETRY is already baked into
    the workspace image as a default, so no-endpoint is a graceful fallback).
    """
    collector_url = shared_settings.get_settings().collector_url
    if not collector_url:
        return {}
    return {
        ENV_CLAUDE_CODE_ENABLE_TELEMETRY: "1",
        ENV_OTEL_EXPORTER_OTLP_ENDPOINT: collector_url,
    }


def _build_workspace_operator_env() -> dict[str, str]:
    """Build the operator co-authorship env for workspace containers.

    agentic-workspace ships a ``prepare-commit-msg`` hook and installs it into
    every workspace at container start, but the hook reads SYN_OPERATOR_NAME and
    SYN_OPERATOR_EMAIL and exits immediately when either is missing. Nothing
    here set them, so the hook has been shipping and no-opping: every agent
    commit was authored by the bot alone and the sponsoring human got no GitHub
    contribution for it.

    Kept separate from the telemetry env rather than folded into it. They answer
    different questions and are configured independently; a single builder would
    make a telemetry misconfiguration able to drop attribution, and vice versa.

    Returns an empty dict when attribution is not fully configured.
    """
    from syn_shared.settings.git_identity import OperatorSettings

    return OperatorSettings().attribution_env


def _build_workspace_env() -> dict[str, str]:
    """Compose the full non-secret environment for workspace containers."""
    env = _build_workspace_telemetry_env()
    env.update(_build_workspace_operator_env())
    return env


async def get_execution_processor() -> WorkflowExecutionProcessor:
    """Wire up WorkflowExecutionProcessor with all dependencies (ISS-196).

    Replaces the old get_execution_engine(); uses the Processor To-Do List
    pattern instead of the imperative WorkflowExecutionEngine.
    """
    event_store = get_event_store()
    await event_store.initialize()

    artifact_storage = await get_artifact_storage()
    conversation_storage = await get_conversation_storage()

    manager = get_projection_manager()
    artifact_query = ArtifactQueryService(manager.artifact_list, content_storage=artifact_storage)

    from syn_adapters.github.client import get_github_client
    from syn_adapters.github.remote_branch_reader import GitHubRemoteBranchReader
    from syn_adapters.projection_stores import get_projection_store
    from syn_adapters.session_inventory.phase_delegations import ChildJournalDelegations
    from syn_adapters.workspace_backends.service.workspace_service import WorkspaceServiceConfig
    from syn_domain.contexts.orchestration.slices.execution_todo.projection import (
        ExecutionTodoProjection,
    )
    from syn_shared.settings.image_verification import ImageVerificationSettings
    from syn_shared.settings.workspace import WorkspaceSettings

    ws_settings = WorkspaceSettings()
    _warn_if_stale_defaults(
        ws_settings.docker_image, ImageVerificationSettings().certificate_identity_regexp
    )
    # The workspace service is the Docker headless path: claude -p and
    # codex exec both run there, keeping the stream-json pipeline, Envoy
    # token accounting, and telemetry.
    ws_config = WorkspaceServiceConfig.from_settings(ws_settings)

    # WHY (issue #726, PR2): the materializer turns ResolvedClaudePlugin
    # entries on each phase into workspace files; the processor passes it
    # through to ``WorkspaceProvisionHandler`` per dispatch.
    claude_plugin_materializer = await get_claude_plugin_materializer()

    # WHY (issue #772): mirrors the claude-plugin materializer above; turns
    # ResolvedSkill entries on each phase into workspace files, then the
    # processor threads it through to WorkspaceProvisionHandler per dispatch.
    skill_materializer = await get_skill_materializer()

    # Session capture (APS-V1-0004). Off unless a store URL is configured, and
    # off is the DEFAULT: no deployment gains a dependency on a store it never
    # asked for. When on, the processor probes each workspace before teardown
    # and records the verdict on the observability lane.
    #
    # `event_store` is the same recorder the rest of Lane 2 writes through, so
    # the capture indicator lands beside the telemetry it explains rather than
    # in a store of its own.
    from syn_adapters.workspace_backends.agentic.session_capture_service import (
        SessionCaptureService,
    )

    _settings = shared_settings.get_settings()
    from syn_api._wiring_inventory import get_inventory_runtime

    capture_source_id = (
        None if _settings.uses_in_memory_stores else get_inventory_runtime().source_instance_id
    )
    session_capture = SessionCaptureService(
        _settings.session_store,
        _settings.app_environment,
        event_store,
    )

    return WorkflowExecutionProcessor(
        execution_repository=get_workflow_execution_repository(),
        session_repository=get_session_repository(),
        workspace_service=build_workspace_service(ws_config, capture_source_id),
        artifact_repository=get_artifact_repository(),
        artifact_content_storage=artifact_storage,
        artifact_query=artifact_query,
        conversation_storage=conversation_storage,
        observability_writer=event_store,
        controller=get_controller(),
        prompt_builder=_build_workspace_prompt,
        command_builder=_build_agent_command,
        todo_projection=ExecutionTodoProjection(store=get_projection_store()),
        # #1310 1.4 (ADR-072 D8): a claimed run folds its own to-do list from these.
        execution_events=get_execution_event_stream(),
        todo_projection_type=ExecutionTodoProjection,
        claude_plugin_materializer=claude_plugin_materializer,
        skill_materializer=skill_materializer,
        session_capture=session_capture,
        session_store=_build_session_store(_settings),
        transcript_reader=StoredTranscriptUsageReader(),
        import_ledger=get_import_ledger(),
        # #1513: records which PR is open from each branch a failing phase
        # left, so a resume continues that PR and never one opened since.
        remote_branches=GitHubRemoteBranchReader(get_github_client),
        owed_cancelled_work=get_projection_store(),  # #1547: refused landed refs, until appended
        # #894: a declared delegation completes only on a delegate its child journal shows succeeded.
        delegation_evidence=ChildJournalDelegations(),
        # #1381: how long shutdown waits to record each running run INTERRUPTED.
        interrupt_budget_seconds=_settings.execution.interrupt_budget_s,
        # #1310 1.3: None (the flag off) is today's path - start and drain here.
        run_queue=await get_execution_run_queue(),
        # ADR-082: None (no usable recipes here) refuses a phase that names one.
        recipe_tools=usable_recipe_tools(),
    )


def build_workspace_service(
    ws_config: WorkspaceServiceConfig, capture_source_instance_id: str | None
) -> WorkspaceService:
    """The production workspace service: the Docker BackendKit under HostCredentials (#1914).

    A function of its own so a test can build exactly what production runs.
    No credential policy is passed, deliberately: the executor this wiring
    serves runs real agents, which need the host's credentials. E2B only when SYN_E2B_ENABLED (#1915).
    """
    from syn_api._wiring_e2b import e2b_client_with_breaker

    e2b = shared_settings.get_settings().e2b
    backend = WorkspaceBackend.selected(e2b)
    return WorkspaceService.create(
        backend=backend,
        e2b=e2b,
        e2b_client=e2b_client_with_breaker() if backend is WorkspaceBackend.E2B else None,
        config=ws_config,
        environment=_build_workspace_env(),
        capture_source_instance_id=capture_source_instance_id,
        platform_tokens=get_platform_token_service(),
        # okrs-51p.30: a phase that asks for 16 GB holds four default shares
        # of this host's memory, which an E2B sandbox does not spend.
        memory_ledger=get_workspace_memory_ledger() if ledger_applies() else None,
    )


def get_workflow_repo():
    """Return the workflow template repository."""
    return get_workflow_repository()


def get_execution_repo():
    """Return the workflow execution repository."""
    return get_workflow_execution_repository()


def get_eval_repo():
    """Return the eval repository (#967)."""
    return get_eval_repository()


def get_session_repo():
    """Return the agent session repository."""
    return get_session_repository()


def get_artifact_repo():
    """Return the artifact repository."""
    return get_artifact_repository()


def get_publisher():
    """Return the event publisher."""
    return get_event_publisher()


class _InMemoryAggregateRepository:
    """Simple in-memory repository for test mode (trigger aggregates).

    InMemoryTriggerQueryStore from the domain layer lacks the save()/get_by_id()
    interface required by domain handlers, so we provide a minimal implementation.

    Uses ``Any`` deliberately: this is a generic test double that stores
    arbitrary aggregates; concrete types are only known at call sites.
    """

    def __init__(self) -> None:
        self._aggregates: dict[str, Any] = {}

    async def get_by_id(self, aggregate_id: str) -> Any:  # noqa: ANN401
        return self._aggregates.get(aggregate_id)

    async def save(self, aggregate: Any) -> None:  # noqa: ANN401
        agg_id = str(aggregate.id) if hasattr(aggregate, "id") else str(aggregate.trigger_id)
        self._aggregates[agg_id] = aggregate

    async def save_new(self, aggregate: Any) -> None:  # noqa: ANN401
        """Persist a brand-new aggregate (mirrors Repository protocol)."""
        await self.save(aggregate)

    async def exists(self, aggregate_id: str) -> bool:
        return aggregate_id in self._aggregates


_test_trigger_repo: _InMemoryAggregateRepository | None = None


def get_trigger_repo():
    """Return the trigger rule repository.

    In test mode, returns a NullRepository since InMemoryTriggerQueryStore
    lacks save()/get_by_id() required by domain handlers.
    """
    settings = shared_settings.get_settings()
    if settings.uses_in_memory_stores:
        global _test_trigger_repo
        if _test_trigger_repo is None:
            _test_trigger_repo = _InMemoryAggregateRepository()
        return _test_trigger_repo

    return get_trigger_repository()


def get_trigger_store():
    """Return the trigger query store."""
    from syn_domain.contexts.github import get_trigger_query_store

    return get_trigger_query_store()


# ---------------------------------------------------------------------------
# Event pipeline (ISS-386) - dedup + unified ingestion
# ---------------------------------------------------------------------------

_event_pipeline_singleton: object | None = None
_webhook_health_tracker_singleton: object | None = None


def get_event_pipeline() -> EventPipeline:
    """Return the singleton EventPipeline with Redis dedup (in-memory fallback)."""
    from syn_domain.contexts.github import EvaluateWebhookHandler, EventPipeline

    global _event_pipeline_singleton
    if _event_pipeline_singleton is not None:
        assert isinstance(_event_pipeline_singleton, EventPipeline)
        return _event_pipeline_singleton
    settings = shared_settings.get_settings()

    dedup = _create_dedup_adapter()
    evaluator = EvaluateWebhookHandler(
        store=get_trigger_store(),
        repository=get_trigger_repo(),
        dispatch_rate_limit=settings.polling.dispatch_rate_limit,
        dispatch_rate_window_seconds=settings.polling.dispatch_rate_window_seconds,
        draft_reader=get_pull_request_draft_reader(),
    )
    pipeline = EventPipeline(
        dedup=dedup,
        evaluator=evaluator,
    )
    _event_pipeline_singleton = pipeline
    return pipeline


def get_pull_request_draft_reader() -> PullRequestDraftPort:
    """The live draft lookup ``check_run`` trigger rules are held back by (#2058)."""
    from syn_adapters.github.client import get_github_client
    from syn_adapters.github.pull_request_draft_reader import GitHubPullRequestDraftReader

    return GitHubPullRequestDraftReader(get_github_client)


def _create_dedup_adapter() -> DedupPort:
    """Create the appropriate dedup adapter based on environment.

    Priority (ADR-060): Postgres (durable) > Redis (cache) > In-memory (tests).
    """
    settings = shared_settings.get_settings()

    if settings.uses_in_memory_stores:
        from syn_adapters.dedup.memory_dedup import InMemoryDedupAdapter

        return InMemoryDedupAdapter()

    # ADR-060: Prefer Postgres for durable dedup that survives restarts
    if settings.syn_observability_db_url:
        try:
            from syn_api._wiring_db import get_shared_db_pool

            pool = get_shared_db_pool()
            if pool is not None:
                from syn_adapters.dedup.postgres_dedup import PostgresDedupAdapter

                ttl_days = max(1, -(-settings.polling.dedup_ttl_seconds // 86400))
                logger.info("EventPipeline using Postgres dedup (ADR-060)")
                return PostgresDedupAdapter(pool, ttl_days=ttl_days)  # type: ignore[arg-type]  # asyncpg.Pool vs AsyncConnectionPool
        except Exception:
            logger.warning(
                "Postgres dedup unavailable; falling back to Redis",
                exc_info=True,
            )

    try:
        from syn_adapters.dedup.redis_dedup import RedisDedupAdapter
        from syn_adapters.redis_client import resilient_redis_client

        redis_client = resilient_redis_client(settings.redis_url)
        logger.info("EventPipeline using Redis dedup")
        return RedisDedupAdapter(
            redis_client,
            ttl_seconds=settings.polling.dedup_ttl_seconds,
        )
    except Exception as exc:
        # ADR-060: Never fall back to in-memory dedup in production --
        # dedup state is lost on restart, causing duplicate workflow executions.
        raise RuntimeError(
            "No durable dedup backend available (Postgres and Redis both failed). "
            "Configure SYN_OBSERVABILITY_DB_URL or REDIS_URL for production. "
            "See ADR-060 (docs/adrs/ADR-060-restart-safe-trigger-deduplication.md)."
        ) from exc


_run_queue_singleton: ExecutionRunQueue | None = None


async def get_execution_run_queue() -> ExecutionRunQueue | None:
    """The Run Queue when `SYN_EXECUTION_RUN_QUEUE_ENABLED` is on, else None (#1310 1.3).

    Postgres or nothing (ADR-060, ADR-072 D2): a queue held in memory loses
    every admitted run on restart, which is the failure the queue exists to
    remove. Its schema is ensured once, on first use.
    """
    global _run_queue_singleton
    if not shared_settings.get_settings().execution.run_queue_enabled:
        return None
    if _run_queue_singleton is not None:
        return _run_queue_singleton
    from syn_api._wiring_db import get_shared_db_pool

    pool = get_shared_db_pool()
    if pool is None:
        raise RuntimeError(
            "SYN_EXECUTION_RUN_QUEUE_ENABLED is on but no Postgres pool is available. "
            "Configure SYN_OBSERVABILITY_DB_URL; the run queue never falls back to "
            "memory (ADR-060)."
        )
    from syn_adapters.execution_runs import PostgresExecutionRunQueue

    queue = PostgresExecutionRunQueue(pool)  # type: ignore[arg-type]  # asyncpg.Pool vs session_inventory Pool
    await queue.ensure_ready()
    _run_queue_singleton = queue
    return queue


def get_webhook_health_tracker() -> WebhookHealthTracker:
    """Return the singleton WebhookHealthTracker."""
    from syn_domain.contexts.github.services import WebhookHealthTracker

    global _webhook_health_tracker_singleton
    if _webhook_health_tracker_singleton is not None:
        assert isinstance(_webhook_health_tracker_singleton, WebhookHealthTracker)
        return _webhook_health_tracker_singleton

    settings = shared_settings.get_settings()
    threshold = settings.polling.webhook_stale_threshold_seconds
    tracker = WebhookHealthTracker(stale_threshold=threshold)
    _webhook_health_tracker_singleton = tracker
    return tracker


# ---------------------------------------------------------------------------
# Pending SHA store (poll-based self-healing, #602)
# ---------------------------------------------------------------------------

_pending_sha_store_singleton: object | None = None


def get_pending_sha_store() -> PendingSHAStore:
    """Return the singleton PendingSHAStore for check-run polling.

    ADR-060: production requires a durable backend. Never silently
    falls back to in-memory -- raises RuntimeError instead.
    """
    global _pending_sha_store_singleton
    if _pending_sha_store_singleton is not None:
        return _pending_sha_store_singleton  # type: ignore[return-value]

    settings = shared_settings.get_settings()

    # Test/offline: use in-memory (guarded by InMemoryAdapter base class)
    if settings.uses_in_memory_stores:
        from syn_adapters.github.pending_sha_store import InMemoryPendingSHAStore

        mem_store: PendingSHAStore = InMemoryPendingSHAStore()
        _pending_sha_store_singleton = mem_store
        return mem_store

    # Production: Postgres required (ADR-060)
    if settings.syn_observability_db_url:
        try:
            from syn_api._wiring_db import get_shared_db_pool

            pool = get_shared_db_pool()
            if pool is not None:
                from syn_adapters.github.postgres_pending_sha_store import (
                    PostgresPendingSHAStore,
                )

                store: PendingSHAStore = PostgresPendingSHAStore(pool)  # type: ignore[arg-type]  # asyncpg.Pool vs AsyncConnectionPool
                _pending_sha_store_singleton = store
                logger.info("PendingSHAStore using Postgres (restart-durable)")
                return store
        except Exception:
            logger.warning(
                "Postgres PendingSHAStore unavailable",
                exc_info=True,
            )

    # ADR-060: NEVER silent fallback to in-memory in production
    msg = (
        "No durable PendingSHAStore backend available. "
        "Configure SYN_OBSERVABILITY_DB_URL for production use."
    )
    raise RuntimeError(msg)


# ---------------------------------------------------------------------------
# Phase 3 additions - execution control, events, conversations, etc.
# ---------------------------------------------------------------------------


_controller_singleton: ExecutionController | None = None


def get_controller() -> ExecutionController:
    """Return a singleton ExecutionController for cancel.

    Returns the same instance on every call so the execution engine and API
    endpoints share the same signal queue; signals enqueued by an HTTP
    endpoint are visible to the engine polling in the same process.

    Uses a Redis-backed signal queue (REDIS_URL env var, defaults to
    redis://localhost:6379/0). Falls back to _NullSignalQueueAdapter only
    if Redis is explicitly unavailable (no URL and no connection possible).

    Wraps: ExecutionController(WorkflowExecutionRepositoryPort, signal_adapter)
    """
    global _controller_singleton
    if _controller_singleton is not None:
        return _controller_singleton

    from syn_adapters.control import ExecutionController

    # The aggregate, not a projection. Admission used to be decided from the
    # execution detail projection through ProjectionControlStateAdapter, which
    # lags the stream - so a request the aggregate would refuse could be
    # admitted and queued (ADR-014 s7). That adapter and its port are gone; the
    # controller rehydrates the aggregate per request instead.
    executions = get_workflow_execution_repository()

    from syn_shared.logging.redaction import redact_url_credentials

    redis_url = shared_settings.get_settings().redis_url
    try:
        from syn_adapters.control.adapters.redis_adapter import RedisSignalQueueAdapter
        from syn_adapters.redis_client import resilient_redis_client

        redis_client = resilient_redis_client(redis_url)
        signal_adapter: SignalQueuePort = RedisSignalQueueAdapter(redis_client)
        logger.info(
            "ExecutionController using Redis signal queue (%s)", redact_url_credentials(redis_url)
        )
    except Exception:
        logger.warning(
            "Redis unavailable (%s); control signals (pause/cancel/resume) will not work",
            redact_url_credentials(redis_url),
            exc_info=True,
        )
        signal_adapter = _NullSignalQueueAdapter()

    _controller_singleton = ExecutionController(
        executions=executions,
        signal_port=signal_adapter,
    )
    return _controller_singleton


logger = logging.getLogger(__name__)


async def require_startable(workflow_id: str) -> None:
    """Every skill and recipe that a stored workflow names can be had, or raise.

    A missing workflow is not this check's business: `handle()` raises
    `WorkflowNotFoundError` for it.
    """
    workflow = await get_workflow_repository().get_by_id(workflow_id)
    if workflow is not None:
        await require_resolvable_skills(workflow)
        await require_servable_recipes(workflow)


async def get_workflow_dispatcher() -> BackgroundWorkflowDispatcher:
    """Create a BackgroundWorkflowDispatcher backed by the processor."""
    handler = await get_execute_workflow_handler()
    return BackgroundWorkflowDispatcher(
        handler,
        # #1557: the ONE budget `POST /execute` also claims from, so trigger,
        # resume and direct starts share SYN_EXECUTION_MAX_CONCURRENT.
        budget=get_execution_budget(),
        # #1557: the durable record of each admitted direct start, which the
        # execution request ProcessManager starts from after a restart.
        requests=get_execution_request_repository(),
        maintenance=get_admission_gate(),
        # ADR-014 s7: the child of an admitted resume starts through this same
        # gate and budget, reading everything it runs from its parent.
        #
        # Passed as a FACTORY, not a handler. Building it here would need the
        # execution processor and repository - and so the observability event
        # store - before any resume exists, which made an unconfigured
        # SYN_OBSERVABILITY_DB_URL break dispatcher construction for every
        # deployment, resuming or not.
        resume_handler=_build_resume_handler,
        launch_eval_for_workflow=admitted_launch_eval,
        # #1003: the same preflight `POST /execute` runs, so a trigger whose
        # skill or recipe cannot be had fails with the message that says why.
        skill_preflight=require_startable,
        # #1310 1.3: starts end at `admitted` in the run queue, awaited inline.
        admits_to_run_queue=shared_settings.get_settings().execution.run_queue_enabled,
    )


def get_event_store_instance() -> AgentEventStore:
    """Return the AgentEventStore for TimescaleDB queries."""
    return get_event_store()


def get_session_observations() -> SessionObservationPort:
    """Return the recorder a session's operations are written to (Lane 2).

    Production: the AgentEventStore that owns the ``agent_events`` hypertable,
    which ``SessionToolsProjection`` then queries. Test and offline: the
    in-memory timeline, which IS that projection there.

    Either way this returns the same object the read path reads, and that is
    the whole point of the function existing. #1034 was a write and a read
    wired to two different lanes with nothing connecting them, so the one
    decision worth hiding behind a name is which lane a session operation
    lives on.
    """
    if shared_settings.get_settings().uses_in_memory_stores:
        return get_in_memory_session_timeline()
    return get_event_store()


def _timescale_pool() -> asyncpg.Pool:
    """The event store's TimescaleDB pool, shared by the Lane 2 query services.

    Raises:
        RuntimeError: If the TimescaleDB pool is not yet initialized.
    """
    pool = get_event_store_instance().pool
    if pool is None:
        raise RuntimeError(
            "TimescaleDB pool is not initialized; ensure_connected() must be called first"
        )
    return pool


def get_session_cost_query():
    """Return a SessionCostQueryService backed by TimescaleDB.

    Read-only service for session cost data; separates reads from
    the write-side projection. See #532.

    Raises:
        RuntimeError: If the TimescaleDB pool is not yet initialized.
    """
    from syn_domain.contexts.agent_sessions import SessionCostQueryService

    return SessionCostQueryService(pool=_timescale_pool())


def get_execution_cost_query():
    """Return an ExecutionCostQueryService backed by TimescaleDB.

    Read-only service for execution cost data; separates reads from
    the write-side projection. See #532.

    Raises:
        RuntimeError: If the TimescaleDB pool is not yet initialized.
    """
    from syn_domain.contexts.orchestration import ExecutionCostQueryService

    return ExecutionCostQueryService(pool=_timescale_pool())


def get_canonical_usage_query():
    """Return a CanonicalUsageQueryService backed by TimescaleDB.

    The ONE source the dashboard's totals read, so the metric card and the
    activity heatmap cannot drift apart again (#932).

    Raises:
        RuntimeError: If the TimescaleDB pool is not yet initialized.
    """
    from syn_domain.contexts.agent_sessions import CanonicalUsageQueryService, CostCalculator

    return CanonicalUsageQueryService(pool=_timescale_pool(), cost_calculator=CostCalculator())


def get_phase_profile_query():
    """Return a PhaseProfileQueryService backed by TimescaleDB (#1716).

    Raises:
        RuntimeError: If the TimescaleDB pool is not yet initialized.
    """
    from syn_domain.contexts.agent_sessions import CostCalculator
    from syn_domain.contexts.orchestration import PhaseProfileQueryService

    return PhaseProfileQueryService(pool=_timescale_pool(), cost_calculator=CostCalculator())


async def get_conversation_store() -> MinioConversationStorage:
    """Return the conversation storage (MinIO-backed)."""
    return await get_conversation_storage()


def get_conversation_log_reader() -> ConversationLogReader:
    """Return the reader for stored conversation-log lines (#1424)."""
    return StoredConversationLogReader()


def get_realtime() -> RealTimeProjection:
    """Return the RealTimeProjection singleton."""
    from syn_adapters.projections.realtime import get_realtime_projection

    return get_realtime_projection()


def _get_budget_checker() -> _BudgetChecker | None:
    """Return the SpendTracker as a budget checker, or None if unavailable."""
    try:
        from syn_tokens.singletons import get_spend_tracker

        return get_spend_tracker()
    except Exception:
        logger.warning("SpendTracker unavailable, dispatch budget checks disabled")
        return None


def get_subscription_coordinator(
    realtime_projection: RealTimeProjection | None = None,
    execution_service: _ExecutionService | None = None,
) -> CoordinatorSubscriptionService:
    """Create the CoordinatorSubscriptionService.

    Wraps: create_coordinator_service(event_store, projection_store, ...)
    """
    from syn_adapters.projection_stores import get_projection_store
    from syn_adapters.subscriptions import create_coordinator_service
    from syn_api._wiring_inventory import get_inventory_runtime

    # Pass TimescaleDB pool to cost projections (#505, #507)
    timescale_pool = None
    with contextlib.suppress(Exception):
        timescale_pool = get_event_store_instance().pool

    settings = shared_settings.get_settings()

    return create_coordinator_service(
        event_store=get_event_store_client(),
        projection_store=get_projection_store(),
        realtime_projection=realtime_projection,
        execution_service=execution_service,
        pool=timescale_pool,
        budget_checker=_get_budget_checker(),
        max_dispatches_per_hour=settings.polling.max_dispatches_per_hour,
        failure_streak_threshold=settings.polling.failure_streak_threshold,
        inventory_replication_manager=(
            None if settings.uses_in_memory_stores else get_inventory_runtime().replication
        ),
        inventory_process_manager=(
            None if settings.uses_in_memory_stores else get_inventory_runtime().processor
        ),
    )


def get_github_settings() -> GitHubAppSettings:
    """Return the GitHubAppSettings instance."""
    from syn_shared.settings.github import get_github_settings as _get

    return _get()


# ---------------------------------------------------------------------------
# Claude plugin injection (issue #726)
#
# See ADR-066: the API tier holds storage + repository wiring only. After the
# Phase A redesign there is no fetcher in the API container -- the CLI clones
# locally and uploads the tree contents inline. Production storage is MinIO;
# tests/offline (``settings.uses_in_memory_stores``) use the in-memory adapter
# guarded by ``InMemoryAdapter``.
#
# Why singletons: the lock + global projections are coordinator-owned read
# models with internal store handles; instantiating fresh per request would
# leak handles. The handlers themselves are cheap to build but follow the
# same singleton pattern as other slices for consistency.
# ---------------------------------------------------------------------------


# WHY each singleton is typed with the concrete handler/projection class:
# the wiring layer is the trust boundary that builds these collaborators, so
# downstream callers (route handlers, services) get precise types and never
# need ``# type: ignore`` at use sites. See feedback_no_any_in_plumbing.
_claude_plugin_storage_singleton: MinioClaudePluginStorage | InMemoryClaudePluginStorage | None = (
    None
)
_register_claude_plugin_handler_singleton: RegisterClaudePluginHandler | None = None
_add_global_claude_plugin_handler_singleton: AddGlobalClaudePluginHandler | None = None
_remove_global_claude_plugin_handler_singleton: RemoveGlobalClaudePluginHandler | None = None
_list_global_claude_plugins_handler_singleton: ListGlobalClaudePluginsHandler | None = None
_list_claude_plugins_handler_singleton: ListClaudePluginsHandler | None = None
_show_claude_plugin_handler_singleton: ShowClaudePluginHandler | None = None
_claude_plugin_resolution_service_singleton: ClaudePluginResolutionService | None = None
_claude_plugin_materializer_singleton: ClaudePluginMaterializer | None = None


def _claude_plugin_registration_repository() -> RepositoryAdapter[
    ClaudePluginRegistrationAggregate
]:
    """Repository for ``ClaudePluginRegistrationAggregate``.

    Always returns the durable ``RepositoryAdapter``; in test/offline mode the
    underlying ESP client is the in-memory MemoryEventStoreClient, so the
    adapter still publishes events through the InMemoryEventPublisher and
    ``sync_published_events_to_projections()`` can dispatch them to the
    lock projection. The Phase 5 slice unit tests still use the bare
    ``InMemoryClaudePluginRegistrationRepository`` directly (no event-store
    plumbing needed there).
    """
    from syn_adapters.storage.repositories import (
        get_claude_plugin_registration_repository as _durable,
    )

    return _durable()


def _global_claude_plugin_registry_repository() -> RepositoryAdapter[
    GlobalClaudePluginRegistryAggregate
]:
    """Repository for ``GlobalClaudePluginRegistryAggregate`` (singleton aggregate)."""
    from syn_adapters.storage.repositories import (
        get_global_claude_plugin_registry_repository as _durable,
    )

    return _durable()


async def get_claude_plugin_storage() -> MinioClaudePluginStorage | InMemoryClaudePluginStorage:
    """Return the claude plugin tree storage adapter (MinIO in prod, in-memory in tests)."""
    global _claude_plugin_storage_singleton
    if _claude_plugin_storage_singleton is not None:
        return _claude_plugin_storage_singleton

    if shared_settings.get_settings().uses_in_memory_stores:
        from syn_adapters.storage.claude_plugin_storage.factory import (
            get_test_claude_plugin_storage,
        )

        _claude_plugin_storage_singleton = get_test_claude_plugin_storage()
        return _claude_plugin_storage_singleton

    from syn_adapters.storage.claude_plugin_storage.factory import (
        get_claude_plugin_storage as _prod,
    )

    _claude_plugin_storage_singleton = await _prod()
    return _claude_plugin_storage_singleton


def get_claude_plugin_lock_projection() -> ClaudePluginLockProjection:
    """Return the claude_plugin_lock projection from the shared registry.

    Critical: route reads + sync_published_events_to_projections writes MUST
    use the same projection instance, otherwise events written by the manager
    are invisible to the route. The projection registry is the single owner.
    """
    from syn_domain.contexts.orchestration.slices.register_claude_plugin.projection import (
        ClaudePluginLockProjection,
    )

    projection = get_projection_manager().get_projection("claude_plugin_lock")
    # WHY assert: ProjectionManager.get_projection returns Any for heterogeneity;
    # narrow it once at the wiring boundary so callers see the precise type.
    assert isinstance(projection, ClaudePluginLockProjection)
    return projection


def get_global_claude_plugins_projection() -> GlobalClaudePluginsProjection:
    """Return the global_claude_plugins projection from the shared registry."""
    from syn_domain.contexts.orchestration.slices.manage_global_claude_plugins.projection import (
        GlobalClaudePluginsProjection,
    )

    projection = get_projection_manager().get_projection("global_claude_plugins")
    assert isinstance(projection, GlobalClaudePluginsProjection)
    return projection


async def get_register_claude_plugin_handler() -> RegisterClaudePluginHandler:
    """Return the ``RegisterClaudePluginHandler`` composed from storage + repo.

    No fetcher dependency after the #726 Phase A redesign; the CLI uploads the
    pre-cloned tree contents inline.
    """
    global _register_claude_plugin_handler_singleton
    if _register_claude_plugin_handler_singleton is not None:
        return _register_claude_plugin_handler_singleton

    from syn_domain.contexts.orchestration.slices.register_claude_plugin import (
        RegisterClaudePluginHandler,
    )

    _register_claude_plugin_handler_singleton = RegisterClaudePluginHandler(
        storage=await get_claude_plugin_storage(),
        repo=_claude_plugin_registration_repository(),
    )
    return _register_claude_plugin_handler_singleton


async def get_add_global_claude_plugin_handler() -> AddGlobalClaudePluginHandler:
    """Return the ``AddGlobalClaudePluginHandler``.

    Phase A redesign: depends on the lock projection rather than the register
    handler. Refuses to add anything that has not been registered first.
    """
    global _add_global_claude_plugin_handler_singleton
    if _add_global_claude_plugin_handler_singleton is not None:
        return _add_global_claude_plugin_handler_singleton

    from syn_domain.contexts.orchestration.slices.manage_global_claude_plugins import (
        AddGlobalClaudePluginHandler,
    )

    _add_global_claude_plugin_handler_singleton = AddGlobalClaudePluginHandler(
        repo=_global_claude_plugin_registry_repository(),
        lock_projection=get_claude_plugin_lock_projection(),
    )
    return _add_global_claude_plugin_handler_singleton


def get_remove_global_claude_plugin_handler() -> RemoveGlobalClaudePluginHandler:
    """Return the ``RemoveGlobalClaudePluginHandler``."""
    global _remove_global_claude_plugin_handler_singleton
    if _remove_global_claude_plugin_handler_singleton is not None:
        return _remove_global_claude_plugin_handler_singleton

    from syn_domain.contexts.orchestration.slices.manage_global_claude_plugins import (
        RemoveGlobalClaudePluginHandler,
    )

    _remove_global_claude_plugin_handler_singleton = RemoveGlobalClaudePluginHandler(
        repo=_global_claude_plugin_registry_repository(),
    )
    return _remove_global_claude_plugin_handler_singleton


def get_list_global_claude_plugins_handler() -> ListGlobalClaudePluginsHandler:
    """Return the ``ListGlobalClaudePluginsHandler``."""
    global _list_global_claude_plugins_handler_singleton
    if _list_global_claude_plugins_handler_singleton is not None:
        return _list_global_claude_plugins_handler_singleton

    from syn_domain.contexts.orchestration.slices.manage_global_claude_plugins import (
        ListGlobalClaudePluginsHandler,
    )

    _list_global_claude_plugins_handler_singleton = ListGlobalClaudePluginsHandler(
        projection=get_global_claude_plugins_projection(),
    )
    return _list_global_claude_plugins_handler_singleton


def get_list_claude_plugins_handler() -> ListClaudePluginsHandler:
    """Return the ``ListClaudePluginsHandler`` (lock projection scan)."""
    global _list_claude_plugins_handler_singleton
    if _list_claude_plugins_handler_singleton is not None:
        return _list_claude_plugins_handler_singleton

    from syn_domain.contexts.orchestration.slices.list_claude_plugins import (
        ListClaudePluginsHandler,
    )

    _list_claude_plugins_handler_singleton = ListClaudePluginsHandler(
        projection=get_claude_plugin_lock_projection(),
    )
    return _list_claude_plugins_handler_singleton


def get_show_claude_plugin_handler() -> ShowClaudePluginHandler:
    """Return the ``ShowClaudePluginHandler`` (lock projection by name+version)."""
    global _show_claude_plugin_handler_singleton
    if _show_claude_plugin_handler_singleton is not None:
        return _show_claude_plugin_handler_singleton

    from syn_domain.contexts.orchestration.slices.show_claude_plugin import (
        ShowClaudePluginHandler,
    )

    _show_claude_plugin_handler_singleton = ShowClaudePluginHandler(
        projection=get_claude_plugin_lock_projection(),
    )
    return _show_claude_plugin_handler_singleton


async def get_claude_plugin_resolution_service() -> ClaudePluginResolutionService:
    """Return the ``ClaudePluginResolutionService`` used by the workflow install path.

    Phase A redesign: validate-only; no register handler dependency.
    """
    global _claude_plugin_resolution_service_singleton
    if _claude_plugin_resolution_service_singleton is not None:
        return _claude_plugin_resolution_service_singleton

    from syn_api.services.claude_plugin_resolution_service import (
        ClaudePluginResolutionService,
    )

    _claude_plugin_resolution_service_singleton = ClaudePluginResolutionService(
        lock_projection=get_claude_plugin_lock_projection(),
        global_projection=get_global_claude_plugins_projection(),
    )
    return _claude_plugin_resolution_service_singleton


async def get_claude_plugin_materializer() -> ClaudePluginMaterializer:
    """Return the process-wide ``ClaudePluginMaterializer`` (issue #726, PR2).

    Construction is async because the storage singleton is async; the
    materializer itself is stateless apart from its LRU cache.
    """
    global _claude_plugin_materializer_singleton
    if _claude_plugin_materializer_singleton is not None:
        return _claude_plugin_materializer_singleton

    from syn_api.services.claude_plugin_materializer import ClaudePluginMaterializer

    storage = await get_claude_plugin_storage()
    _claude_plugin_materializer_singleton = ClaudePluginMaterializer(storage=storage)
    return _claude_plugin_materializer_singleton


def reset_claude_plugin_singletons() -> None:
    """Reset every claude-plugin singleton (test isolation only)."""
    global _claude_plugin_storage_singleton
    global _register_claude_plugin_handler_singleton
    global _add_global_claude_plugin_handler_singleton
    global _remove_global_claude_plugin_handler_singleton
    global _list_global_claude_plugins_handler_singleton
    global _list_claude_plugins_handler_singleton
    global _show_claude_plugin_handler_singleton
    global _claude_plugin_resolution_service_singleton
    global _claude_plugin_materializer_singleton

    _claude_plugin_storage_singleton = None
    _register_claude_plugin_handler_singleton = None
    _add_global_claude_plugin_handler_singleton = None
    _remove_global_claude_plugin_handler_singleton = None
    _list_global_claude_plugins_handler_singleton = None
    _list_claude_plugins_handler_singleton = None
    _show_claude_plugin_handler_singleton = None
    _claude_plugin_resolution_service_singleton = None
    _claude_plugin_materializer_singleton = None


# ── Skill wiring (issue #772) ───────────────────────────────────────
#
# Mirrors the claude-plugin wiring block above. Skills have no global scope
# in this plan, so there is no global-registry projection/handler here.

_skill_storage_singleton: MinioSkillStorage | InMemorySkillStorage | None = None
_register_skill_handler_singleton: RegisterSkillHandler | None = None
_skill_resolution_service_singleton: SkillResolutionService | None = None
_skill_materializer_singleton: SkillMaterializer | None = None


async def get_skill_storage() -> MinioSkillStorage | InMemorySkillStorage:
    """Get the configured skill storage adapter (production singleton)."""
    global _skill_storage_singleton
    if _skill_storage_singleton is not None:
        return _skill_storage_singleton

    if shared_settings.get_settings().uses_in_memory_stores:
        from syn_adapters.storage.skill_storage.factory import get_test_skill_storage

        _skill_storage_singleton = get_test_skill_storage()
        return _skill_storage_singleton

    from syn_adapters.storage.skill_storage.factory import get_skill_storage as _prod

    _skill_storage_singleton = await _prod()
    return _skill_storage_singleton


def get_skill_lock_projection() -> SkillLockProjection:
    """Return the skill_lock projection from the shared registry.

    WHY assert isinstance: the projection manager stores projections keyed by
    name as ``CheckpointedProjection``; the concrete type is only known at
    this call site, so an isinstance check keeps every downstream caller
    fully typed without ``# type: ignore`` (see feedback_no_any_in_plumbing).
    """
    from syn_domain.contexts.orchestration.slices.register_skill.projection import (
        SkillLockProjection,
    )

    projection = get_projection_manager().get_projection("skill_lock")
    assert isinstance(projection, SkillLockProjection)
    return projection


async def get_register_skill_handler() -> RegisterSkillHandler:
    """Return the process-wide ``RegisterSkillHandler`` singleton (issue #772)."""
    global _register_skill_handler_singleton
    if _register_skill_handler_singleton is not None:
        return _register_skill_handler_singleton

    from syn_adapters.storage.repositories import get_skill_registration_repository
    from syn_domain.contexts.orchestration.slices.register_skill import RegisterSkillHandler

    _register_skill_handler_singleton = RegisterSkillHandler(
        storage=await get_skill_storage(),
        repo=get_skill_registration_repository(),
    )
    return _register_skill_handler_singleton


async def get_skill_resolution_service() -> SkillResolutionService:
    """Return the process-wide ``SkillResolutionService`` singleton (issue #772)."""
    global _skill_resolution_service_singleton
    if _skill_resolution_service_singleton is not None:
        return _skill_resolution_service_singleton

    from syn_api.services.skill_resolution_service import SkillResolutionService

    _skill_resolution_service_singleton = SkillResolutionService(
        lock_projection=get_skill_lock_projection(),
    )
    return _skill_resolution_service_singleton


async def get_skill_materializer() -> SkillMaterializer:
    """Return the process-wide ``SkillMaterializer`` (issue #772).

    Mirrors ``get_claude_plugin_materializer``: construction is async because
    the storage singleton is async; the materializer itself is stateless
    apart from its LRU cache.
    """
    global _skill_materializer_singleton
    if _skill_materializer_singleton is not None:
        return _skill_materializer_singleton

    from syn_api.services.skill_materializer import SkillMaterializer

    storage = await get_skill_storage()
    _skill_materializer_singleton = SkillMaterializer(storage=storage)
    return _skill_materializer_singleton


def reset_skill_singletons() -> None:
    """Reset every skill singleton (test isolation only)."""
    global _skill_storage_singleton
    global _register_skill_handler_singleton
    global _skill_resolution_service_singleton
    global _skill_materializer_singleton

    _skill_storage_singleton = None
    _register_skill_handler_singleton = None
    _skill_resolution_service_singleton = None
    _skill_materializer_singleton = None


def _warn_if_stale_defaults(image: str, identity: str) -> None:
    """Name a copied, previously shipped image or signer identity at startup (#1398).

    ``.env`` overrides the code defaults and ``.env.example`` carries the
    defaults of the day it was copied, so any update path that does not rewrite
    ``.env`` keeps the old image, or verifies new images against the old
    publisher and refuses them. ``just selfhost-update`` migrates both; this
    names the condition for every other path (npx setup, hand-managed hosts)
    without overriding an operator's configuration.
    """
    from syn_shared.settings.workspace_image_migration import stale_default_notes

    for note in stale_default_notes(image, identity):
        logger.warning("%s", note)


_platform_token_service_singleton: PlatformTokenService | None = None


def get_platform_token_service() -> PlatformTokenService:
    """Platform tokens for workspace access to the API (ADR-072).

    OFF (the default) wires no store at all, which the service treats as
    "refuse everything, issue nothing". ON wires Redis - grants must survive a
    restart, or every running phase loses its token - and in-memory only under
    test/offline (ADR-060).
    """
    global _platform_token_service_singleton
    if _platform_token_service_singleton is not None:
        return _platform_token_service_singleton

    from syn_adapters.platform_access import (
        InMemoryPlatformTokenStore,
        PlatformTokenService,
        PlatformTokenStore,
        RedisPlatformTokenStore,
    )

    settings = shared_settings.get_settings()
    access = settings.platform_access
    store: PlatformTokenStore | None = None
    if access.enabled:
        if settings.uses_in_memory_stores:
            store = InMemoryPlatformTokenStore()
        else:
            from syn_adapters.redis_client import resilient_redis_client

            store = RedisPlatformTokenStore(resilient_redis_client(settings.redis_url))
        logger.info("Workspace platform access ENABLED (read-only tokens, ADR-072)")
    _platform_token_service_singleton = PlatformTokenService(
        store,
        max_ttl_seconds=access.token_ttl_seconds,
        workspace_api_url=access.workspace_api_url,
    )
    return _platform_token_service_singleton
