"""Types for WorkflowExecutionProcessor dependency injection."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    ExecutablePhase,
    ExecutionMetrics,
    FailureClassification,
    PhaseResult,
    QuarantinedRef,
    ReportedFailureReason,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch import AgentLaunch
from syn_domain.repository import Repository
from syn_shared.agents import AgentRunner

if TYPE_CHECKING:
    from datetime import datetime

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.agent_sessions.domain.aggregate_session.AgentSessionAggregate import (
        AgentSessionAggregate,
    )
    from syn_domain.contexts.artifacts import PhaseOutputFile
    from syn_domain.contexts.artifacts.domain.aggregate_artifact.ArtifactAggregate import (
        ArtifactAggregate,
    )
    from syn_domain.contexts.orchestration._shared.TodoValueObjects import TodoItem
    from syn_domain.contexts.orchestration.domain.aggregate_execution.WorkflowExecutionAggregate import (
        WorkflowExecutionAggregate,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch_observation import (
        AgentLaunchObserver,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.AgentExecutionHandler import (
        AgentExecutionResult,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.ObservabilityCollector import (
        ObservabilityCollector,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.phase_cost_limit import (
        PhaseCostLimit,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.phase_push import (
        PushObserver,
    )


@dataclass
class PhaseOutputCache:
    """What each completed phase produced, cached for one processor run (#988).

    A phase outputs a DIRECTORY, so two shapes are needed and must not drift:
    ``primary`` is the one string per phase that prompt substitution wants, and
    ``files`` is the whole output tree the next workspace is rebuilt from.
    Created per ``run()`` and never held as processor instance state - the
    dispatcher shares one processor across concurrent executions, so instance
    state would let one execution read another's phase outputs.
    """

    primary: dict[str, str] = field(default_factory=dict)
    files: dict[str, list[PhaseOutputFile]] = field(default_factory=dict)

    def record(self, phase_id: str, primary: str | None, files: list[PhaseOutputFile]) -> None:
        """Record what a phase produced. Empty results are not recorded, so a
        phase whose artifacts have not landed yet still falls back to the
        projection rather than resolving to an authoritative empty tree."""
        if primary:
            self.primary[phase_id] = primary
        if files:
            self.files[phase_id] = files

    def append(self, phase_id: str, files: list[PhaseOutputFile]) -> None:
        """Add files a phase OWNS but did not write: an evidence gate's reports
        (plan §A.6). ``record`` replaces, and the cache wins over the
        projection, so a gate that recorded would hide the phase's own output
        live. A file at a path already held replaces that file only. Never
        touches ``primary``: a report must not become the phase's alias."""
        if not files:
            return
        added = {f.source_path for f in files}
        kept = [f for f in self.files.get(phase_id, []) if f.source_path not in added]
        self.files[phase_id] = kept + files


PromptBuilder = Callable[
    [ExecutablePhase, str, str, str | None, dict[str, str], dict[str, Any]],
    Awaitable[str],
]

CommandBuilder = Callable[[ExecutablePhase, str], AgentLaunch]
Runner = AgentRunner


class TodoProjection(Protocol):
    """Protocol for the to-do list projection used by the processor."""

    async def get_pending(self, execution_id: str) -> list[TodoItem]: ...


class ExecutionRepository(Protocol):
    """Repository for WorkflowExecution aggregates."""

    async def save(self, aggregate: WorkflowExecutionAggregate) -> None: ...
    async def save_new(self, aggregate: WorkflowExecutionAggregate) -> None: ...
    async def get_by_id(self, aggregate_id: str) -> WorkflowExecutionAggregate | None: ...


# SessionLifecycleManager hands this repository to the agent_sessions slice
# handlers, which take `Repository[AgentSessionAggregate]` (#1034). A second
# protocol declaring a subset of the same four methods for the same aggregate
# only re-opens the gap it closed, so this is that protocol, named for the
# role it plays here.
type SessionRepository = Repository[AgentSessionAggregate]


class EvidenceStepDriver(Protocol):
    """Drives one RUN_EVIDENCE_STEP to-do (`EvidenceStepHandler`, plan §A.5)."""

    async def handle(
        self,
        todo: TodoItem,
        aggregate: WorkflowExecutionAggregate,
        save: Callable[[WorkflowExecutionAggregate], Awaitable[None]],
        outputs: PhaseOutputCache,
    ) -> None: ...


@dataclass(frozen=True)
class UnwiredEvidenceSteps:
    """The default until the adapters are wired (A.15 PR 6): a gate cannot open
    before then, so a RUN_EVIDENCE_STEP reaching this is a wiring fault."""

    async def handle(
        self,
        todo: TodoItem,
        aggregate: WorkflowExecutionAggregate,
        save: Callable[[WorkflowExecutionAggregate], Awaitable[None]],
        outputs: PhaseOutputCache,
    ) -> None:
        del aggregate, save, outputs
        msg = f"RUN_EVIDENCE_STEP for {todo.execution_id}: no EvidenceStepHandler wired"
        raise RuntimeError(msg)


UNWIRED_EVIDENCE_STEPS: EvidenceStepDriver = UnwiredEvidenceSteps()


class ArtifactRepository(Protocol):
    """Repository for Artifact aggregates."""

    async def save(self, aggregate: ArtifactAggregate) -> None: ...
    async def get_by_id(self, aggregate_id: str) -> ArtifactAggregate | None: ...


class AgentHandlerProtocol(Protocol):
    """Structural Protocol for AgentExecutionHandler.

    Defines the contract for running an agent phase. Any class that satisfies this
    Protocol — including ``FakeAgentExecutionHandler`` in tests — will break pyright
    if ``AgentExecutionHandler.handle()`` ever changes its signature, preventing silent
    drift between the real handler and its test doubles.

    Usage in tests::

        processor = WorkflowExecutionProcessor(
            ...
            agent_handler=FakeAgentExecutionHandler.cancelled(),
        )
    """

    async def handle(
        self,
        todo: TodoItem,
        workspace: ManagedWorkspace,
        agent_env: dict[str, str],
        claude_cmd: list[str],
        session_id: str,
        agent_model: str | None,
        timeout_seconds: int,
        collector: ObservabilityCollector | None = None,
        runner: Runner = AgentRunner.CLAUDE,
        on_launch: AgentLaunchObserver | None = None,
        cost_limit: PhaseCostLimit | None = None,
        on_push: PushObserver | None = None,
        on_leader: Callable[[str], None] | None = None,
    ) -> AgentExecutionResult: ...


@dataclass(frozen=True)
class WorkflowExecutionResult:
    """Immutable execution outcome."""

    workflow_id: str
    execution_id: str
    status: str
    started_at: datetime
    completed_at: datetime | None = None
    phase_results: list[PhaseResult] = field(default_factory=list)
    artifact_ids: list[str] = field(default_factory=list)
    metrics: ExecutionMetrics = field(default_factory=ExecutionMetrics)
    error_message: str | None = None
    failure_classification: FailureClassification = FailureClassification.UNCLASSIFIED
    """What kind of failure ended this run, for a run that failed (#1357).

    Here because this is the OTHER way an execution reaches a caller: the
    synchronous dispatch response is built from this object, not from the
    read model the projections write, so a classification that stopped at the
    event would be absent from exactly the response that reports a run the
    caller just asked for. `UNCLASSIFIED` on the completed and cancelled
    paths, where there is no failure to classify and `status` says so.
    """
    reported_failure_reason: ReportedFailureReason | None = None
    """What the failing phase SAID caused it (#1372), None when it said nothing.

    The report, beside the measurement above and never folded into it (#1392).
    A caller dispatching a run synchronously is exactly the reader who wants
    both: what the platform recorded, and what its agent said about it.
    """
    unrecorded_work: tuple[QuarantinedRef, ...] = ()
    """A cancel's landed refs that neither the event store nor the owed store
    took (#1547). Empty on every run whose work is on record: a cancel naming
    refs here was NOT handled, and its PR has not been told yet."""

    @property
    def unrecorded_work_error(self) -> str | None:
        """Why this run is a failure however its status reads, None when it is not (#1547).

        One sentence for every path that reports a run - the synchronous API
        and the background dispatcher - naming each ref and commit, because
        this result and the log it reaches may be the only places left that
        hold them.
        """
        if not self.unrecorded_work:
            return None
        refs = ", ".join(f"{ref.ref} at {ref.commit}" for ref in self.unrecorded_work)
        return (
            f"Execution {self.execution_id} was cancelled but its landed work was NOT "
            f"recorded; recover these refs by hand: {refs}"
        )
