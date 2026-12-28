"""Antigravity (``agy``) stream processor for workflow execution.

Parses ``agy --output-format stream-json`` into the same Lane-2 collector calls
and the same ``StreamResult`` as the claude and codex processors. A sibling of
those two rather than a shared base, for the reason ``CodexStreamProcessor``
gives. NOT ROUTED YET: ``AgentProvider`` has no antigravity member, so no phase
can select it until the workspace image carries ``agy`` and its login.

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
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, TypedDict, cast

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
    AntigravityStepState,
    AntigravityStepType,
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

_MAX_PREVIEW_LEN = 500
_MAX_FAULT_LEN = 160
_COMMAND_EXIT = re.compile(r"Command exited with code (-?\d+)\.")
_AUTH_FAULT = re.compile(r"authentication (?:failed|required)", re.IGNORECASE)


class _Usage(TypedDict, total=False):
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int


class _ToolError(TypedDict, total=False):
    message: str


class _ToolInfo(TypedDict, total=False):
    parameters: dict[str, object]
    output: str
    error: _ToolError


class _Step(TypedDict, total=False):
    conversation_id: str
    step_index: int
    state: str
    step_type: str
    tool_name: str
    text_delta: str
    usage: _Usage
    tool_info: _ToolInfo


class _Result(TypedDict, total=False):
    conversation_id: str
    status: str
    response: str
    error: str
    num_turns: int
    usage: _Usage


def _count(value: object) -> int:
    return int(value) if isinstance(value, int | float) else 0


@dataclass(frozen=True)
class _Tokens:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read: int = 0

    @classmethod
    def read(cls, usage: object) -> _Tokens | None:
        if not isinstance(usage, dict):
            return None
        return cls(
            input_tokens=_count(usage.get("input_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
            cache_read=_count(usage.get("cache_read_tokens")),
        )

    def __add__(self, other: _Tokens) -> _Tokens:
        return _Tokens(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read + other.cache_read,
        )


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
    def read(cls, use_id: str, step: _Step) -> _ToolCall:
        native = str(step.get("tool_name", "unknown"))
        name = ANTIGRAVITY_TOOL_NAMES.get(native, native)
        parameters = _tool_info(step).get("parameters")
        if not isinstance(parameters, dict):
            parameters = {}
        command = parameters.get("CommandLine")
        subject = command if isinstance(command, str) else parameters.get("Path")
        return cls(
            use_id=use_id,
            name=name,
            is_command=native == ANTIGRAVITY_COMMAND_TOOL,
            subject=subject if isinstance(subject, str) else json.dumps(parameters),
            changes_nothing=tool_call_changes_nothing(name, command),
            outside=tool_call_reaches_outside(name, command),
        )


def _tool_info(step: _Step) -> _ToolInfo:
    info = step.get("tool_info")
    return info if isinstance(info, dict) else {}


def _tool_outcome(call: _ToolCall, step: _Step) -> tuple[bool, str]:
    """Whether the tool did what it was asked, and what it printed.

    A command succeeded only if its output SAYS it exited 0. One that states no
    exit status, a command moved to the background for example, has not been
    seen to succeed, and the ledger of shipped work reads this.
    """
    info = _tool_info(step)
    error = info.get("error")
    if step.get("state") == AntigravityStepState.ERROR or error:
        message = error.get("message") if isinstance(error, dict) else error
        return False, str(message or "")
    output = str(info.get("output") or "")
    if not call.is_command:
        return True, output
    exit_line = _COMMAND_EXIT.match(output)
    return exit_line is not None and int(exit_line.group(1)) == 0, output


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
        self._observed = _Tokens()
        self._model_calls = 0
        #: Steps already counted, so a repeated DONE is not billed twice.
        self._finished_steps: set[str] = set()
        #: Text of the leader's response steps that have not finished yet.
        self._partial_text: dict[str, str] = {}
        self._last_agent_message: str | None = None
        self._verdict_reader = VerdictReader()
        self._result: _Result | None = None

    @property
    def leader_native_session_id(self) -> str | None:
        """The conversation id this run announced, readable even if the stream raised (#859)."""
        return self._leader_id

    def note_unforwarded_line(self, line: str) -> None:
        """Take the leader id from a line the stream read but never delivered (#859)."""
        event = _parse(line)
        if event is not None and event.get("event") == AntigravityEvent.INIT:
            self._note_leader(event.get("conversation_id"))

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

        reported = _Tokens.read(self._result.get("usage")) if self._result else None
        if reported is not None and reported != self._observed:
            logger.warning(
                "Antigravity reported %s but its steps add up to %s (phase=%s)",
                reported,
                self._observed,
                self._phase_id,
            )
        totals = reported or self._observed
        cost = self._estimate_cost(totals)
        duration_ms = int((time.monotonic() - started_at) * 1000)
        await self._collector.record_session_summary(
            total_cost_usd=cost,
            input_tokens=totals.input_tokens,
            output_tokens=totals.output_tokens,
            cache_creation=0,
            cache_read=totals.cache_read,
            num_turns=self._model_calls or None,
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
                cache_read=reported.cache_read,
            )
            if reported is not None
            else None,
            duration_ms=duration_ms,
            num_turns=self._model_calls,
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
        event = _parse(line)
        if event is None:
            return
        kind = event.get("event")
        payload = event.get(kind) if isinstance(kind, str) else None
        if not isinstance(payload, dict):
            return
        if kind == AntigravityEvent.INIT:
            self._note_leader(event.get("conversation_id"))
            if self._announced_model is None:
                self._announced_model = announced_model_from(payload.get("model"))
                self._collector.note_observed_model(self._announced_model)
        elif kind == AntigravityEvent.STEP_UPDATE:
            await self._handle_step(cast("_Step", payload))
        elif kind == AntigravityEvent.RESULT:
            self._handle_result(cast("_Result", payload))

    def _note_leader(self, conversation_id: object) -> None:
        """FIRST wins: a delegate's line must not rebind the leader (#895)."""
        if self._leader_id is None and isinstance(conversation_id, str) and conversation_id.strip():
            self._leader_id = conversation_id

    async def _handle_step(self, step: _Step) -> None:
        step_type = step.get("step_type")
        if step_type == AntigravityStepType.USER_INPUT:
            return
        step_id = f"{step.get('conversation_id', '')}:{step.get('step_index', '')}"
        if step_type == AntigravityStepType.TOOL:
            await self._handle_tool(step_id, step)
        elif step_type == AntigravityStepType.AGENT_RESPONSE:
            self._collector.note_agent_activity(changed_nothing=True)
            self._read_text(step_id, step)
        else:
            # A step type nobody has seen may have done anything, anywhere.
            self._collector.note_agent_activity(outside=True)
        await self._record_usage(step_id, step)
        if step.get("state") != AntigravityStepState.ACTIVE:
            self._finished_steps.add(step_id)

    async def _handle_tool(self, step_id: str, step: _Step) -> None:
        call = _ToolCall.read(step_id, step)
        self._collector.note_agent_activity(
            changed_nothing=call.changes_nothing, outside=call.outside
        )
        if step_id in self._finished_steps:
            return
        if step.get("state") == AntigravityStepState.ACTIVE:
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

    def _read_text(self, step_id: str, step: _Step) -> None:
        """Collect a response's text, and read it once the response is complete.

        Only the leader's: what a subagent says is not the phase's conclusion.
        """
        if step.get("conversation_id") != self._leader_id or step_id in self._finished_steps:
            return
        said = self._partial_text.pop(step_id, "") + str(step.get("text_delta") or "")
        if step.get("state") == AntigravityStepState.ACTIVE:
            self._partial_text[step_id] = said
        else:
            self._take_message(said)

    def _take_message(self, said: str) -> None:
        if said.strip():
            self._last_agent_message = said
            self._verdict_reader.read(said)

    async def _record_usage(self, step_id: str, step: _Step) -> None:
        used = _Tokens.read(step.get("usage"))
        if (
            used is None
            or step_id in self._finished_steps
            or step.get("state") == AntigravityStepState.ACTIVE
        ):
            return
        self._observed += used
        self._model_calls += 1
        self._tokens.record(used.input_tokens, used.output_tokens, 0, used.cache_read)
        await self._collector.record_token_usage(
            used.input_tokens,
            used.output_tokens,
            cache_creation=0,
            cache_read=used.cache_read,
            model=self._announced_model,
        )
        spend(
            self._cost_limit,
            self._pricing_model(),
            used.input_tokens,
            used.output_tokens,
            0,
            used.cache_read,
        )

    def _handle_result(self, result: _Result) -> None:
        self._result = result
        # Repeats the last response, so reading it again changes nothing. It is
        # the only copy if that step's own lines were lost.
        self._take_message(str(result.get("response") or ""))

    def _error_reason(self) -> str | None:
        if self._result is None:
            return MISSING_RESULT_REASON
        status = str(self._result.get("status") or "")
        if status == ANTIGRAVITY_STATUS_SUCCESS:
            return None
        return antigravity_fault_reason(
            str(self._result.get("error") or f"status {status or 'missing'}")
        )

    def _pricing_model(self) -> str | None:
        return RecordedModel(
            observed=self._announced_model, requested=self._agent_model
        ).pricing_model

    def _estimate_cost(self, totals: _Tokens) -> float | None:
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
                cache_read=totals.cache_read,
            )
        )


def _parse(line: str) -> dict[str, object] | None:
    """The event on ``line``, or None: stdout also carries text that is not one."""
    if not line.lstrip().startswith("{"):
        return None
    try:
        event = json.loads(line)
    except json.JSONDecodeError:
        logger.debug("Unparseable `{`-leading antigravity line: %s", line[:100])
        return None
    return event if isinstance(event, dict) else None
