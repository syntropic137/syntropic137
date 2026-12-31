"""Antigravity (``agy``) stream processor for workflow execution.

Parses ``agy --output-format stream-json`` into the same Lane-2 collector calls
and the same ``StreamResult`` as the claude and codex processors. A sibling of
those two rather than a shared base, for the reason ``CodexStreamProcessor``
gives. ``AgentExecutionHandler`` selects it for ``AgentRunner.ANTIGRAVITY``; no
execution starts on that provider yet (``NOT_OFFERED_YET``).

What the real recordings under ``tests/fixtures/antigravity`` establish:

- ``init`` names the model, so rows are written live and never held.
- Every model call reports its own usage, on the DONE of its ``agent_response``
  step. So, as with claude, a cost limit can stop the run part way.
- ``input_tokens`` EXCLUDES ``cache_read_tokens``, and ``output_tokens``
  INCLUDES ``thinking_tokens`` (``total_tokens`` is input plus output). Codex is
  the opposite on both counts.
- A shell command that fails still ends ``DONE``. Its exit status is only in the
  output's first line, "Command exited with code 3.".
- A tool that fails ends ``ERROR``, with the message under ``tool_info.error``.
- ``result`` always comes last, also when the run was refused or interrupted.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from syn_domain.contexts.orchestration.slices.execute_workflow.announced_model import (
    announced_model_from,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.CancelSignalPoller import (
    CancelSignalPoller,
    StreamRead,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
    ApiErrorType,
    InterruptibleWorkspace,
    ReportedUsage,
    StreamResult,
    api_error_with_message,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.external_effect import (
    tool_call_reaches_outside,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_cost_limit import (
    limit_exceeded,
    spend,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_verdict import VerdictReader
from syn_domain.contexts.orchestration.slices.execute_workflow.side_effect_free import (
    tool_call_changes_nothing,
)
from syn_shared.antigravity_stream import (
    ANTIGRAVITY_COMMAND_TOOL,
    ANTIGRAVITY_STATUS_SUCCESS,
    ANTIGRAVITY_TOOL_NAMES,
    AntigravityEvent,
    AntigravityInit,
    AntigravityResult,
    AntigravityStep,
    AntigravityStepState,
    AntigravityStepType,
    AntigravityToolInfo,
    AntigravityToolParameters,
    AntigravityUsage,
    load_antigravity_json,
    parse_antigravity_line,
)
from syn_shared.observed_model import RecordedModel
from syn_shared.pricing import cost_json_number, resolve_model_pricing

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from syn_adapters.control import ExecutionController
    from syn_domain.contexts.orchestration.slices.execute_workflow.CodexStreamProcessor import (
        CodexObservabilityRecorder,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.phase_cost_limit import (
        PhaseCostLimit,
    )
    from syn_domain.contexts.orchestration.slices.execute_workflow.TokenAccumulator import (
        TokenAccumulator,
    )

logger = logging.getLogger(__name__)

MISSING_RESULT_REASON: Final[str] = "antigravity stream ended without a result event"
BROKEN_STREAM_REASON: Final[str] = "antigravity stream held an event that could not be read"

_MAX_PREVIEW_LEN = 500
_MAX_FAULT_LEN = 160
_COMMAND_EXIT = re.compile(r"Command exited with code (-?\d+)\.")
_AUTH_FAULT = re.compile(r"authentication (?:failed|required)", re.IGNORECASE)


@dataclass(frozen=True)
class _ToolCall:
    """One tool step, in the vocabulary the platform uses for every harness."""

    use_id: str
    name: str
    is_command: bool
    subject: str
    changes_nothing: bool
    outside: bool

    @classmethod
    def read(cls, use_id: str, step: AntigravityStep) -> _ToolCall:
        native = step.tool_name or "unknown"
        name = ANTIGRAVITY_TOOL_NAMES.get(native, native)
        info = step.tool_info or AntigravityToolInfo()
        given = info.parameters or AntigravityToolParameters()
        return cls(
            use_id=use_id,
            name=name,
            is_command=native == ANTIGRAVITY_COMMAND_TOOL,
            subject=given.command or given.path or given.model_dump_json(exclude_none=True),
            changes_nothing=tool_call_changes_nothing(name, given.command),
            outside=tool_call_reaches_outside(name, given.command),
        )


def _is_finished(step: AntigravityStep) -> bool:
    """Only a state known to be final ends a step; its outcome is read once, then."""
    return step.state in (AntigravityStepState.DONE, AntigravityStepState.ERROR)


def _tool_outcome(call: _ToolCall, step: AntigravityStep) -> tuple[bool, str]:
    """Whether the tool did what it was asked, and what it printed.

    A command succeeded only if its output SAYS it exited 0. One that states no
    exit status, a command moved to the background for example, has not been
    seen to succeed, and the ledger of shipped work reads this.
    """
    info = step.tool_info or AntigravityToolInfo()
    if step.state == AntigravityStepState.ERROR or info.error is not None:
        return False, (info.error.message if info.error is not None else None) or ""
    output = info.output or ""
    if not call.is_command:
        return True, output
    exit_line = _COMMAND_EXIT.match(output)
    return exit_line is not None and int(exit_line.group(1)) == 0, output


def _is_a_lost_event(line: str) -> bool:
    """Whether an unreadable line held an event the platform has to read.

    One that is not one proper JSON object may have been any event. One that has
    the name or the payload of a known event may have reported a failure, which a
    later success must not hide.
    """
    try:
        event = load_antigravity_json(line)
    except ValueError:
        return True
    return not isinstance(event, dict) or any(
        known in event or known == event.get("event") for known in AntigravityEvent
    )


def antigravity_fault_reason(message: str) -> str:
    """The reason text agy's own words about a failed run are reported under."""
    said = message.strip()[:_MAX_FAULT_LEN]
    if _AUTH_FAULT.search(said):
        # Claude's label, as for a codex login fault, so the one classifier
        # both already go through reads it as an auth failure (#1605).
        return api_error_with_message(ApiErrorType.AUTHENTICATION, f"antigravity login - {said}")
    return f"antigravity reported: {said}"


class AntigravityStreamProcessor:
    """Processes one ``agy`` NDJSON event stream."""

    def __init__(
        self,
        tokens: TokenAccumulator,
        collector: CodexObservabilityRecorder,
        controller: ExecutionController | None,
        execution_id: str,
        phase_id: str,
        agent_model: str | None,
        cost_limit: PhaseCostLimit | None = None,
    ) -> None:
        self._tokens = tokens
        self._collector = collector
        self._phase_id = phase_id
        self._agent_model = agent_model
        self._cost_limit = cost_limit
        self._cost_limit_reason: str | None = None
        self._cancel_poller = CancelSignalPoller(controller=controller, execution_id=execution_id)
        self._announced_model: str | None = None
        self._leader_id: str | None = None
        self._observed = AntigravityUsage()
        #: Tool calls whose start is recorded, so a repeated ACTIVE is not a second one.
        self._started_calls: set[str] = set()
        #: Steps already counted, so a repeated DONE is not billed twice.
        self._finished_steps: set[str] = set()
        #: Text of the leader's response steps that have not finished yet.
        self._partial_text: dict[str, str] = {}
        self._last_agent_message: str | None = None
        self._verdict_reader = VerdictReader()
        self._result: AntigravityResult | None = None
        #: The first failed result. A later success does not take it back.
        self._failed: AntigravityResult | None = None
        self._broken = False

    @property
    def leader_native_session_id(self) -> str | None:
        """The conversation id this run announced, readable even if the stream raised (#859)."""
        return self._leader_id

    def note_unforwarded_line(self, line: str) -> None:
        """Take the leader id from a line the stream read but never delivered (#859)."""
        event = parse_antigravity_line(line)
        if event is not None and event.event == AntigravityEvent.INIT:
            self._note_leader(event.conversation_id)

    async def process_stream(
        self,
        stream: AsyncIterator[str],
        workspace: InterruptibleWorkspace,
    ) -> StreamResult:
        """Process the event stream until it ends or the run is interrupted."""
        started_at = time.monotonic()
        conversation_lines: list[str] = []
        read = StreamRead(self._cancel_poller, workspace)
        async with contextlib.aclosing(read.lines(stream)) as lines:
            async for line in lines:
                if line.strip():
                    conversation_lines.append(line)
                stop, reason = await self._step(line, read.line_count, workspace)
                if stop:
                    read.stop(reason)
                    break

        result = self._result or AntigravityResult()
        reported = result.usage
        if reported is not None and reported != self._observed:
            logger.warning(
                "Antigravity reported %s but its steps add up to %s (phase=%s)",
                reported,
                self._observed,
                self._phase_id,
            )
        totals = reported or self._observed
        cost = self._estimate_cost(totals)
        # The harness's own turn count and clock when it gave them, as for claude.
        seconds = result.duration_seconds
        if seconds is None:
            seconds = time.monotonic() - started_at
        duration_ms = int(seconds * 1000)
        await self._collector.record_session_summary(
            total_cost_usd=cost,
            input_tokens=totals.input_tokens,
            output_tokens=totals.output_tokens,
            cache_creation=0,
            cache_read=totals.cache_read_tokens,
            num_turns=result.num_turns,
            duration_ms=duration_ms,
            totals_are_authoritative=reported is not None,
        )
        return StreamResult(
            line_count=read.line_count,
            interrupt_requested=read.interrupt_requested,
            interrupt_reason=read.interrupt_reason,
            verdict=self._verdict_reader.verdict,
            conversation_lines=conversation_lines,
            total_cost_usd=cost,
            reported_usage=ReportedUsage(
                input_tokens=reported.input_tokens,
                output_tokens=reported.output_tokens,
                cache_creation=0,
                cache_read=reported.cache_read_tokens,
            )
            if reported is not None
            else None,
            duration_ms=duration_ms,
            num_turns=result.num_turns,
            error_reason=self._error_reason(),
            leader_native_session_id=self._leader_id,
            last_agent_message=self._last_agent_message,
            announced_model=self._announced_model,
            cost_limit_reason=self._cost_limit_reason,
        )

    async def _step(
        self, line: str, line_count: int, workspace: InterruptibleWorkspace
    ) -> tuple[bool, str | None]:
        """Process one line; ``(True, reason)`` when the agent was interrupted."""
        poll = await self._cancel_poller.check(line_count)
        if poll.should_interrupt:
            await workspace.interrupt()
            return True, poll.reason
        await self._process_line(line)
        over = limit_exceeded(self._cost_limit)
        if over is None:
            return False, None
        logger.warning("Phase %s %s - interrupting the agent", self._phase_id, over)
        self._cost_limit_reason = over
        await workspace.interrupt()
        return True, over

    async def _process_line(self, line: str) -> None:
        if "{" not in line:
            # Plain text. With a brace it may be an event that something got in
            # front of or around, so it has to be read, or it breaks the stream.
            return
        event = parse_antigravity_line(line)
        if event is not None and event.init is not None:
            self._note_init(event.conversation_id, event.init)
        elif event is not None and event.result is not None:
            self._handle_result(event.result)
        elif event is not None and event.step_update is not None:
            await self._handle_step(event.step_update)
        else:
            # It may be a tool call in a shape a newer agy uses, so a restart on
            # another agent must not assume that nothing happened.
            self._collector.note_agent_activity(outside=True)
            self._broken |= _is_a_lost_event(line)
            logger.warning("Unreadable antigravity line: %s", line[:100])

    def _note_init(self, conversation_id: str | None, init: AntigravityInit) -> None:
        self._note_leader(conversation_id)
        if self._announced_model is None:
            self._announced_model = announced_model_from(init.model)
            self._collector.note_observed_model(self._announced_model)

    def _note_leader(self, conversation_id: str | None) -> None:
        """FIRST wins: a delegate's line must not rebind the leader (#895)."""
        if self._leader_id is None and conversation_id and conversation_id.strip():
            self._leader_id = conversation_id

    async def _handle_step(self, step: AntigravityStep) -> None:
        if step.step_type == AntigravityStepType.USER_INPUT:
            return
        step_id = f"{step.conversation_id}:{step.step_index}"
        if step.step_type == AntigravityStepType.TOOL:
            await self._handle_tool(step_id, step)
        elif step.step_type == AntigravityStepType.AGENT_RESPONSE:
            self._collector.note_agent_activity(changed_nothing=True)
            self._read_text(step_id, step)
        else:
            # A step type nobody has seen may have done anything, anywhere.
            self._collector.note_agent_activity(outside=True)
        await self._record_usage(step_id, step)
        if _is_finished(step):
            self._finished_steps.add(step_id)

    async def _handle_tool(self, step_id: str, step: AntigravityStep) -> None:
        call = _ToolCall.read(step_id, step)
        self._collector.note_agent_activity(
            changed_nothing=call.changes_nothing, outside=call.outside
        )
        if step_id in self._finished_steps:
            return
        if not _is_finished(step):
            if step_id in self._started_calls:
                return
            self._started_calls.add(step_id)
            await self._collector.record_tool_started(
                tool_name=call.name,
                tool_use_id=call.use_id,
                input_preview=call.subject[:_MAX_PREVIEW_LEN],
                changes_nothing=call.changes_nothing,
            )
            return
        success, output = _tool_outcome(call, step)
        if call.is_command:
            await self._collector.note_command_ended(call.use_id, call.subject, success, output)
        await self._collector.record_tool_completed(
            tool_name=call.name,
            tool_use_id=call.use_id,
            success=success,
            output_preview=output[:_MAX_PREVIEW_LEN] or None,
            changes_nothing=call.changes_nothing,
        )

    def _read_text(self, step_id: str, step: AntigravityStep) -> None:
        """Collect a response's text, and read it once the response is complete.

        Only the leader's: what a subagent says is not the phase's conclusion.
        """
        if step.conversation_id != self._leader_id or step_id in self._finished_steps:
            return
        said = self._partial_text.pop(step_id, "") + (step.text_delta or "")
        if not _is_finished(step):
            self._partial_text[step_id] = said
        else:
            self._take_message(said)

    def _take_message(self, said: str) -> None:
        if said.strip():
            self._last_agent_message = said
            self._verdict_reader.read(said)

    async def _record_usage(self, step_id: str, step: AntigravityStep) -> None:
        used = step.usage
        if used is None or step_id in self._finished_steps or not _is_finished(step):
            return
        self._observed = self._observed.plus(used)
        self._tokens.record(used.input_tokens, used.output_tokens, 0, used.cache_read_tokens)
        await self._collector.record_token_usage(
            used.input_tokens,
            used.output_tokens,
            cache_creation=0,
            cache_read=used.cache_read_tokens,
            model=self._announced_model,
        )
        self._spend(used)

    def _spend(self, used: AntigravityUsage) -> None:
        spend(
            self._cost_limit,
            self._pricing_model(),
            used.input_tokens,
            used.output_tokens,
            0,
            used.cache_read_tokens,
        )

    def _handle_result(self, result: AntigravityResult) -> None:
        if self._result is None and result.usage is not None:
            # A call whose own line was lost still spent from the phase's budget.
            self._spend(result.usage.beyond(self._observed))
        self._result = result
        if self._failed is None and result.status != ANTIGRAVITY_STATUS_SUCCESS:
            self._failed = result
        # Repeats the last response, so reading it again changes nothing. It is
        # the only copy if that step's own lines were lost.
        self._take_message(result.response or "")

    def _error_reason(self) -> str | None:
        if self._failed is not None:
            said = self._failed.error or f"status {self._failed.status or 'missing'}"
            return antigravity_fault_reason(said)
        if self._broken:
            return BROKEN_STREAM_REASON
        return MISSING_RESULT_REASON if self._result is None else None

    def _pricing_model(self) -> str | None:
        return RecordedModel(
            observed=self._announced_model, requested=self._agent_model
        ).pricing_model

    def _estimate_cost(self, totals: AntigravityUsage) -> float | None:
        """What the run costs at published rates; None, never a guess, without one.

        On a fixed plan nobody is billed this. It is what makes runs comparable.
        """
        model = self._pricing_model()
        pricing = resolve_model_pricing(model) if model is not None else None
        if pricing is None:
            return None
        return cost_json_number(
            pricing.calculate_cost(
                totals.input_tokens,
                totals.output_tokens,
                cache_creation=0,
                cache_read=totals.cache_read_tokens,
            )
        )
