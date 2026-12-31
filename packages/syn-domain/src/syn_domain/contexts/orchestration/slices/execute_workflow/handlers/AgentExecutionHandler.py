"""AgentExecutionHandler — launches container, streams output (ISS-196).

Extracted from WorkflowExecutionEngine stream processing section (lines 961-1001).
Delegates telemetry to ObservabilityCollector.

Reports AgentExecutionCompletedCommand to the aggregate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from syn_domain.contexts.artifacts import ContentType
from syn_domain.contexts.orchestration._shared.offered_providers import require_offered_provider
from syn_domain.contexts.orchestration.domain.aggregate_execution.WorkflowExecutionAggregate import (
    AgentExecutionCompletedCommand,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch_observation import (
    AgentLaunchEvidence,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.AntigravityStreamProcessor import (
    AntigravityStreamProcessor,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.CodexStreamProcessor import (
    MISSING_TERMINAL_TURN_REASON,
    CodexStreamProcessor,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.errors import (
    ExitStatusUnavailableError,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
    EventStreamProcessor,
    StreamResult,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.SubagentTracker import (
    SubagentTracker,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.TokenAccumulator import (
    TokenAccumulator,
)
from syn_shared.agents import AgentProvider, AgentRunner

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from syn_adapters.control import ExecutionController
    from syn_adapters.workspace_backends.service.credential_keeper import CredentialLapse
    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration._shared.TodoValueObjects import (
        TodoItem,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch_observation import (
        AgentLaunchObserver,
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

logger = logging.getLogger(__name__)

_PROVIDER_OF: Final[dict[str, str]] = {"agy": AgentProvider.ANTIGRAVITY}
"""The provider an executable belongs to, where the two have different names."""

type _StreamProcessor = EventStreamProcessor | CodexStreamProcessor | AntigravityStreamProcessor


def _credential_lapse_reporter(
    phase_id: str, collector: ObservabilityCollector | None
) -> Callable[[CredentialLapse], Awaitable[None]]:
    """What the phase does when its git credential expires unrenewed (#725).

    A phase warning, always, and an observability event when there is a
    collector to take one. Never silent: an agent whose pushes are about to
    fail is precisely what an operator watching this phase needs to hear.
    """

    async def report(lapse: CredentialLapse) -> None:
        expired_at = lapse.expired_at.isoformat() if lapse.expired_at is not None else None
        logger.warning(
            "[PHASE %s] The agent's git credential expired at %s and was not renewed "
            "(%d attempt(s), last error: %s). Pushes and gh calls will fail until a "
            "renewal succeeds.",
            phase_id,
            expired_at or "an unknown time",
            lapse.attempts,
            lapse.last_error,
        )
        if collector is not None:
            await collector.record_git_credential_lapsed(
                expired_at=expired_at, attempts=lapse.attempts, last_error=lapse.last_error
            )

    return report


def _detect_exit_code(
    stream_result: StreamResult,
    workspace: ManagedWorkspace,
    phase_id: str,
    tokens: TokenAccumulator,
) -> int | None:
    """What the agent's process exited with, or None if nothing observed it.

    0 IS RETURNED ONLY WHEN THE VALUE IS EXPLICITLY 0 (#1319). The workspace
    reports None whenever no stream status was ever completed, and that
    includes a container removed out from under the run - so returning 0 for
    None made "exited cleanly" and "nobody was left to watch" the same answer.
    They are opposite situations needing opposite responses, and 0 is the one
    that gets acted on. The caller turns this None into a failure carrying no
    status at all; see `ExitStatusUnavailableError`.

    THERE IS NO EXCEPTION FOR A CANCELLED RUN (#1341). One used to live here,
    returning 0 when `interrupt_requested` was set, on the reasoning that the
    caller routes cancellation on that flag and never reads this number. The
    reasoning was wrong twice over: `record_phase_conversation` stores
    `success = exit_code == 0` one hop BEFORE that routing runs, so every
    cancelled phase's transcript was filed as a success; and "no consumer reads
    it" describes today's callers, not the value, which was free to mean
    "exited cleanly" to any consumer added later.

    A cancelled run is expressed by the PATH it takes - `ExecutionCancelledEvent`,
    which carries no exit status at all - so this number never had to carry that
    meaning. Interrupting a process tells you that it was asked to stop, not what
    it stopped with; the status is as unobserved here as anywhere else, and None
    says so. `_run_headless` reads `interrupt_requested` itself to tell a
    cancellation from a genuinely unexplained one.
    """
    stream_exit_code = workspace.last_stream_exit_code
    if stream_exit_code is None:
        return None
    if stream_exit_code != 0:
        logger.error(
            "Agent CLI exited with code %d (phase=%s, lines=%d)",
            stream_exit_code,
            phase_id,
            stream_result.line_count,
        )
        return stream_exit_code
    if tokens.input_tokens == 0 and tokens.output_tokens == 0:
        logger.warning(
            "Agent produced 0 tokens (phase=%s, lines=%d) — CLI may have failed to start",
            phase_id,
            stream_result.line_count,
        )
    return 0


#: The only directory a phase's work survives in (ADR-036). ArtifactCollector
#: collects exactly this glob, so "did the phase produce anything" and "will
#: anything be collected" are the same question, asked of the same path.
_OUTPUT_ARTIFACT_GLOB: Final[str] = "artifacts/output/**/*"


async def _produced_deliverable(workspace: ManagedWorkspace, phase_id: str) -> bool:
    """Whether the phase left a non-empty TEXT file in artifacts/output/.

    A binary file does not count. A screenshot is evidence a report cites, not
    the report: since #1648 a verify phase writes its PNGs BEFORE its report,
    so "any file exists" completed a codex stream that died between the two
    and handed the next phase pictures with no verdict (exec-8fb041217a15).
    The test is the one `primary_text` applies when it picks what stands for a
    phase's output, judged by the same `ContentType.of`.

    Fails CLOSED: if the workspace cannot be read, the answer is "no", so a
    phase is never completed on the strength of a check that did not run.
    """
    try:
        collected = await workspace.collect_files(patterns=[_OUTPUT_ARTIFACT_GLOB])
    except Exception:
        logger.exception(
            "Could not read artifacts/output/ to judge a broken codex stream "
            "(phase=%s) - treating the phase as having produced nothing",
            phase_id,
        )
        return False
    return any(
        content and not ContentType.of(content, path).is_binary for path, content in collected
    )


async def _exit_code_after_stream_verdict(
    *,
    runner: AgentRunner,
    stream_result: StreamResult,
    exit_code: int | None,
    workspace: ManagedWorkspace,
    phase_id: str,
) -> int | None:
    """``exit_code``, overridden to 1 when the stream itself says the run failed.

    For codex and antigravity. The antigravity parser gives an ``error_reason``
    for any ``result`` that is not a success, and for a broken stream;
    what ``agy`` exits with then is not measured, so it is not relied on.

    The codex parser reserves ``error_reason`` for a BROKEN stream (malformed
    JSON, no terminal ``turn.completed``), and that verdict has to outrank a
    process that exited 0: exiting cleanly says nothing about whether the
    stream the process wrote was complete.

    ONE exception (issue #1111), codex only: a stream that simply stopped before
    ``turn.completed``, having produced the phase's deliverable, is a telemetry
    gap and not a failed phase. Failing it discards finished work and skips
    every downstream phase - three complete codex reviews were lost this way in
    twelve hours. An auth failure or a malformed line still fails here, because
    it carries a DIFFERENT reason and because a codex that never authenticated
    writes nothing to artifacts/output.

    A ``None`` exit code is returned untouched. "Nobody observed the exit" is
    not a verdict this can improve on, and it is the caller's to fail (#1319);
    turning it into a number here would be the same invention that issue is
    about, just one function further down.
    """
    if runner == AgentRunner.CLAUDE or stream_result.error_reason is None or exit_code != 0:
        return exit_code
    if stream_result.error_reason == MISSING_TERMINAL_TURN_REASON and (
        await _produced_deliverable(workspace, phase_id)
    ):
        logger.warning(
            "Codex stream ended without turn.completed but the phase produced "
            "a deliverable (phase=%s) - completing with ESTIMATED usage",
            phase_id,
        )
        return exit_code
    return 1


@dataclass(frozen=True)
class FinalUsage:
    """A phase's end-of-run token totals, and whether the harness itself reported them.

    Both facts are decided in one place because they must never disagree. The
    numbers say what the phase used; ``is_authoritative`` says who counted
    them, and consumers need the second to know what the first is worth:

    - **Authoritative** - the harness emitted its terminal ``result`` event and
      these are its own cumulative totals. They REPLACE anything accumulated
      mid-stream, which is the whole point of preferring them: per-turn deltas
      double-count the context re-sent on every turn, so the accumulated sum is
      normally far HIGHER than the truth.
    - **Estimated** - the process died before reporting (timeout, SIGKILL), so
      these are the deltas observed while it ran. Partial, but real: a phase
      killed after an hour of tool calls did not cost nothing (#1164).

    Collapsing the two into bare numbers is what made a killed phase read as
    $0.00 - the totals were reset to the result event's zeros, and no consumer
    could tell "spent nothing" from "never got to say".
    """

    input_tokens: int
    output_tokens: int
    cache_creation: int
    cache_read: int
    is_authoritative: bool

    @classmethod
    def resolve(cls, stream_result: StreamResult, tokens: TokenAccumulator) -> FinalUsage:
        """Take the harness's own totals when it reported them, else what was observed.

        The question is whether the harness reported, NOT how much it reported.
        Those come apart at exactly one value: a run that finished having used
        nothing reports ``0/0``, and reading that as "no report" hands its
        authoritative answer back to the accumulator, which is the opposite of
        what happened. `reported_usage` is present iff a terminal event was
        parsed, so presence is the whole test (#1164).
        """
        reported = stream_result.reported_usage
        if reported is not None:
            return cls(
                input_tokens=reported.input_tokens,
                output_tokens=reported.output_tokens,
                cache_creation=reported.cache_creation,
                cache_read=reported.cache_read,
                is_authoritative=True,
            )
        return cls(
            input_tokens=tokens.input_tokens,
            output_tokens=tokens.output_tokens,
            cache_creation=tokens.cache_creation_tokens,
            cache_read=tokens.cache_read_tokens,
            is_authoritative=False,
        )


class AgentExecutionResult:
    """What one agent run produced: what it spent, how it ended, what to report.

    `command` is the completion to hand the aggregate, and it is None for a run
    that did not complete. A CANCELLED run is the case: it has no exit status to
    report and nothing to claim, and `AgentExecutionCompletedEvent.exit_code` is
    an `int`, because a completion always exited with something. Rather than
    invent a number to fill that field on a run that never reached it - which is
    the #1319 defect wearing the cancel path as a disguise (#1341) - there is no
    command, and the processor routes the cancellation instead.

    `exit_code` is the authoritative status for consumers that only need to know
    how the process ended, and it is None on exactly the same terms as anywhere
    else: nothing observed one. Reading it rather than `command.exit_code` is
    what lets those consumers run before the completion is decided, which is
    where the transcript recorder sits.

    `launch_failed` records that the agent process never started, which the
    invocation lifecycle reports as its own outcome (#1398).

    `usage` is what the phase spent and is always real, cancelled or not: a run
    killed after an hour of tool calls did not cost nothing (#1164).
    """

    __slots__ = (
        "command",
        "exit_code",
        "launch_failed",
        "primary_failure",
        "stream_result",
        "subagents",
        "tokens",
        "usage",
    )

    def __init__(
        self,
        stream_result: StreamResult,
        tokens: TokenAccumulator,
        subagents: SubagentTracker,
        command: AgentExecutionCompletedCommand | None,
        *,
        exit_code: int | None = None,
        usage: FinalUsage | None = None,
        launch_failed: bool = False,
    ) -> None:
        self.stream_result = stream_result
        self.tokens = tokens
        self.subagents = subagents
        self.command = command
        # A command IS a completion, so it carries the status; `exit_code` is
        # read only when there is no command to take it from. Keeping the two
        # from disagreeing matters more than saving the caller an argument.
        self.exit_code = command.exit_code if command is not None else exit_code
        self.usage = usage if usage is not None else FinalUsage.resolve(stream_result, tokens)
        self.launch_failed = launch_failed
        #: Set only on a FALLBACK run that failed too (PC-83): who failed
        #: first and why, so the phase's error carries both failures.
        self.primary_failure: str | None = None


async def _stream_observing_launch(
    processor: _StreamProcessor,
    workspace: ManagedWorkspace,
    launch: AgentLaunchEvidence,
    *,
    claude_cmd: list[str],
    timeout_seconds: int,
    agent_env: dict[str, str],
    phase_id: str,
    collector: ObservabilityCollector | None,
) -> StreamResult:
    """Run the agent's stream to its end, with ``launch`` settled however it ends.

    The launch fact is never taken from the marker alone: it is
    announced before the exec it predicts, so a failed exec is decided
    by the status the process finally returns (#1065). The agent's first
    line after the marker already decides it, and is recorded live so a
    working agent is visible while it works (#1717); every other case
    is settled AFTER the stream.
    `finally`, because an agent that announced itself and then blew up
    mid-stream still existed, and the exception must not swallow that.

    The transport is told which name to announce under, rather than the
    observer being told by the stream which name to believe. That is the
    whole of the forgery defence: `launch.wrapper_name` exists before
    this stream does, so no line on it can become the name that counts.

    The credential is kept fresh for exactly as long as the agent runs
    (#725): an installation token lives an hour, a phase may not. The
    renewal task is this process's, not the event store's - after a
    crash the container it would renew is gone too.
    """
    try:
        async with workspace.keep_git_credential_fresh(
            on_lapse=_credential_lapse_reporter(phase_id, collector)
        ):
            return await processor.process_stream(
                launch.observing(
                    workspace.stream(
                        claude_cmd,
                        timeout_seconds=timeout_seconds,
                        environment=agent_env,
                        wrapper_name=launch.wrapper_name,
                    ),
                ),
                workspace,
            )
    finally:
        await launch.settle(workspace.last_stream_exit_code)


async def _record_session_summary(
    collector: ObservabilityCollector | None,
    runner: AgentRunner,
    stream_result: StreamResult,
    usage: FinalUsage,
) -> None:
    """Emit the phase's Lane 2 session_summary with its end-of-run totals (ISS-217).

    Only for claude: the codex and antigravity processors already emit theirs
    (single-layer).

    `total_cost_usd` stays whatever the harness said, including None: a
    NULL cost is priced downstream from these tokens and this model,
    which is exactly the estimate wanted for a phase that was killed
    before it could report one. Passing 0.0 instead would be taken as
    authoritative and priced verbatim.
    """
    if collector is None or runner != AgentRunner.CLAUDE:
        return
    await collector.record_session_summary(
        total_cost_usd=stream_result.total_cost_usd,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_creation=usage.cache_creation,
        cache_read=usage.cache_read,
        num_turns=stream_result.num_turns,
        duration_ms=stream_result.duration_ms,
        totals_are_authoritative=usage.is_authoritative,
    )


def _assemble_result(
    *,
    todo: TodoItem,
    session_id: str,
    exit_code: int | None,
    stream_result: StreamResult,
    usage: FinalUsage,
    tokens: TokenAccumulator,
    subagents: SubagentTracker,
    launch_failed: bool,
) -> AgentExecutionResult:
    """The run's result: with a completion command iff an exit status was observed.

    A None ``exit_code`` reaching here is a cancellation (the caller has
    already raised for every other unobserved exit), and it gets no command:
    there is no status to put on one, and nothing is owed one (#1341).
    """
    assert todo.phase_id is not None
    if exit_code is None:
        return AgentExecutionResult(
            stream_result=stream_result,
            tokens=tokens,
            subagents=subagents,
            command=None,
            exit_code=None,
            usage=usage,
            launch_failed=launch_failed,
        )

    command = AgentExecutionCompletedCommand(
        execution_id=todo.execution_id,
        phase_id=todo.phase_id,
        session_id=session_id,
        exit_code=exit_code,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_creation_tokens=usage.cache_creation,
        cache_read_tokens=usage.cache_read,
        # Onto the command, and from there onto the event, so a restart
        # between here and artifact collection cannot lose the salvage
        # input (#1195, #1300).
        last_agent_message=stream_result.last_agent_message,
        reported_side_effects=stream_result.verdict.reported_side_effects,
        reported_review_verdict=stream_result.verdict.reported_review_verdict,
        reported_evidence=stream_result.verdict.reported_evidence,
    )

    return AgentExecutionResult(
        stream_result=stream_result,
        tokens=tokens,
        subagents=subagents,
        command=command,
        usage=usage,
        launch_failed=launch_failed,
    )


class AgentExecutionHandler:
    """Launches agent in container, streams output via EventStreamProcessor.

    Reports AgentExecutionCompletedCommand.
    """

    def __init__(
        self,
        controller: ExecutionController | None,
    ) -> None:
        self._controller = controller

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
        runner: AgentRunner = AgentRunner.CLAUDE,
        on_launch: AgentLaunchObserver | None = None,
        cost_limit: PhaseCostLimit | None = None,
        on_push: PushObserver | None = None,
        on_leader: Callable[[str], None] | None = None,
    ) -> AgentExecutionResult:
        """Run agent in workspace and stream output.

        Streams `claude_cmd` (claude -p, codex exec or agy) through the
        workspace and parses stream-json into Lane-2 events.

        ``on_launch`` is notified once the agent process is known to exist -
        from here, not from the caller, because this is the first frame that
        can tell the difference (#1047, #1065).

        ``on_push`` is told of each push the agent's workspace reports
        (PC-128); claude streams only - codex's stream carries no hook output.

        ``on_leader`` is told the id the harness announced on EVERY exit from
        the stream, a raise or a cancellation included, so teardown capture can
        still bind its verdict to the right session (#859).
        """
        assert todo.phase_id is not None
        # Before the process starts, whoever called. The runner says how the
        # stream is read, the argv what runs, and a caller gives them apart. The
        # launch wrapper is a shell, so the CLI is not the argv's first word.
        for provider in (runner, *(_PROVIDER_OF.get(word) for word in claude_cmd)):
            require_offered_provider(provider, phase_id=todo.phase_id)

        tokens = TokenAccumulator()
        subagents = SubagentTracker()

        return await self._run_headless(
            runner=runner,
            todo=todo,
            workspace=workspace,
            agent_env=agent_env,
            claude_cmd=claude_cmd,
            session_id=session_id,
            agent_model=agent_model,
            timeout_seconds=timeout_seconds,
            collector=collector,
            tokens=tokens,
            subagents=subagents,
            on_launch=on_launch,
            cost_limit=cost_limit,
            on_push=on_push,
            on_leader=on_leader,
        )

    def _select_stream_processor(
        self,
        *,
        runner: AgentRunner,
        tokens: TokenAccumulator,
        subagents: SubagentTracker,
        todo: TodoItem,
        workspace: ManagedWorkspace,
        session_id: str,
        agent_model: str | None,
        collector: ObservabilityCollector | None,
        cost_limit: PhaseCostLimit | None = None,
        on_push: PushObserver | None = None,
    ) -> _StreamProcessor:
        """Pick the stream processor for a headless phase."""
        assert todo.phase_id is not None
        if runner == AgentRunner.CODEX:
            assert collector is not None
            return CodexStreamProcessor(
                tokens=tokens,
                collector=collector,
                controller=self._controller,
                execution_id=todo.execution_id,
                phase_id=todo.phase_id,
                session_id=session_id,
                agent_model=agent_model,
                # The workspace IS the rollout source: codex wrote the file
                # inside this container, so the thing that can still reach it
                # is the thing that still holds the container (#1284). Passing
                # it here rather than reading the model later is what keeps the
                # read inside the container's lifetime - by collection time the
                # workspace is torn down and the only copy is gone.
                rollout=workspace,
                cost_limit=cost_limit,
            )
        if runner == AgentRunner.ANTIGRAVITY:
            assert collector is not None
            return AntigravityStreamProcessor(
                tokens=tokens,
                collector=collector,
                controller=self._controller,
                execution_id=todo.execution_id,
                phase_id=todo.phase_id,
                agent_model=agent_model,
                cost_limit=cost_limit,
            )
        if runner != AgentRunner.CLAUDE:
            raise ValueError(f"no stream processor for runner {runner!r}")
        return EventStreamProcessor(
            tokens=tokens,
            subagents=subagents,
            observability=None,  # Not used when collector is provided
            controller=self._controller,
            execution_id=todo.execution_id,
            phase_id=todo.phase_id,
            session_id=session_id,
            workspace_id=getattr(workspace, "id", None),
            agent_model=agent_model,
            collector=collector,
            cost_limit=cost_limit,
            on_push=on_push,
        )

    async def _run_headless(
        self,
        *,
        runner: AgentRunner,
        todo: TodoItem,
        workspace: ManagedWorkspace,
        agent_env: dict[str, str],
        claude_cmd: list[str],
        session_id: str,
        agent_model: str | None,
        timeout_seconds: int,
        collector: ObservabilityCollector | None,
        tokens: TokenAccumulator,
        subagents: SubagentTracker,
        on_launch: AgentLaunchObserver | None,
        cost_limit: PhaseCostLimit | None = None,
        on_push: PushObserver | None = None,
        on_leader: Callable[[str], None] | None = None,
    ) -> AgentExecutionResult:
        """Stream a headless (claude -p / codex exec / agy) phase and build its result."""
        assert todo.phase_id is not None
        processor = self._select_stream_processor(
            runner=runner,
            tokens=tokens,
            subagents=subagents,
            todo=todo,
            workspace=workspace,
            session_id=session_id,
            agent_model=agent_model,
            collector=collector,
            cost_limit=cost_limit,
            on_push=on_push,
        )

        launch = AgentLaunchEvidence(on_launch)
        try:
            stream_result = await _stream_observing_launch(
                processor,
                workspace,
                launch,
                claude_cmd=claude_cmd,
                timeout_seconds=timeout_seconds,
                agent_env=agent_env,
                phase_id=todo.phase_id,
                collector=collector,
            )
        finally:
            # `finally`: a run cancelled or broken after the harness announced
            # itself still has a transcript to capture, and without its id a
            # decoy left in the spool reads as CAPTURED (#859). A cancel inside
            # the launch marker's await never delivered the first line, which
            # is where the id is, so it is read from what the marker held.
            if launch.unforwarded_line is not None:
                processor.note_unforwarded_line(launch.unforwarded_line)
            if on_leader is not None and processor.leader_native_session_id:
                on_leader(processor.leader_native_session_id)

        exit_code = _detect_exit_code(stream_result, workspace, todo.phase_id, tokens)
        exit_code = await _exit_code_after_stream_verdict(
            runner=runner,
            stream_result=stream_result,
            exit_code=exit_code,
            workspace=workspace,
            phase_id=todo.phase_id,
        )

        # Resolved ONCE, for both lanes. The session_summary used to be written
        # straight from `stream_result.result_*` while the completion command used
        # the accumulator fallback, so a killed phase reported its real tokens
        # to the aggregate and zeros to observability - and observability is
        # what the cost ledger reads (#1164).
        usage = FinalUsage.resolve(stream_result, tokens)

        await _record_session_summary(collector, runner, stream_result, usage)

        # AFTER the session summary above, and that order is deliberate: the
        # tokens a phase burned are Lane 2 and are true whether or not anyone
        # saw the process exit. Raising before the summary would make an
        # unobservable exit also an uncosted one.
        #
        # There is no `exit_code` to put on the command, so no command is
        # built. `AgentExecutionCompletedCommand` can only say the run
        # completed with a number, and the one thing known here is that the
        # number is unknown - writing 0 into it is exactly the lie #1319 is
        # about. The failure path records the status as absent instead.
        #
        # A CANCELLATION IS NOT AN UNEXPLAINED EXIT, and this is the only place
        # that can tell them apart (#1341). Both arrive here with no status,
        # because the stream loop interrupts the process and breaks without
        # waiting for one - so an unobserved status is the ORDINARY end of a
        # cancelled run, not a rare one. The difference is that here we know
        # why: we asked it to stop. Raising would report the user's own cancel
        # as a failed execution, so the run returns normally and the processor
        # routes it on `interrupt_requested`, as it already does. It returns
        # WITHOUT a command: there is still no status, and nothing is owed one.
        if exit_code is None and not stream_result.interrupt_requested:
            raise ExitStatusUnavailableError(todo.phase_id, lines_seen=stream_result.line_count)

        return _assemble_result(
            todo=todo,
            session_id=session_id,
            exit_code=exit_code,
            stream_result=stream_result,
            usage=usage,
            tokens=tokens,
            subagents=subagents,
            launch_failed=launch.launch_failed,
        )
