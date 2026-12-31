"""AntigravityStreamProcessor against streams recorded from the real ``agy`` CLI.

Recorded 2026-12-28 with ``gemini-4-neon-low`` (only the working directory was
rewritten): ``tools_and_failures`` reads, searches, edits, runs a command that
exits 3 and views a file that is not there; ``not_logged_in`` ran in an empty
HOME; ``interrupted`` got SIGINT during ``sleep 60``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterable

    from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
        StreamResult,
    )

from syn_domain.contexts.orchestration.slices.execute_workflow.AntigravityStreamProcessor import (
    BROKEN_STREAM_REASON,
    MISSING_RESULT_REASON,
    AntigravityStreamProcessor,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_cost_limit import (
    PhaseCostLimit,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.TokenAccumulator import (
    TokenAccumulator,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.upstream_failure import (
    UPSTREAM_FAILURES,
    UpstreamFailureKind,
)

pytestmark = pytest.mark.unit

_FIXTURES = Path(__file__).resolve().parents[6] / "tests" / "fixtures" / "antigravity"


@dataclass(frozen=True)
class _Summary:
    input_tokens: int
    num_turns: int | None
    authoritative: bool


@dataclass
class _Collector:
    started: list[tuple[str, str]] = field(default_factory=list)
    completed: list[tuple[str, bool, str | None]] = field(default_factory=list)
    commands: list[tuple[str, bool]] = field(default_factory=list)
    usage: list[tuple[int, int, int, str | None]] = field(default_factory=list)
    activity: list[tuple[bool, bool]] = field(default_factory=list)
    models: list[str | None] = field(default_factory=list)
    summaries: list[_Summary] = field(default_factory=list)

    def note_agent_activity(self, *, changed_nothing: bool = False, outside: bool = False) -> None:
        self.activity.append((changed_nothing, outside))

    def note_observed_model(self, model: str | None) -> None:
        self.models.append(model)

    async def note_command_ended(
        self, tool_use_id: str, command: str, success: bool, output: str
    ) -> None:
        self.commands.append((command, success))

    async def record_tool_started(
        self,
        tool_name: str,
        tool_use_id: str,
        input_preview: str,
        skill_name: str | None = None,
        *,
        changes_nothing: bool = False,
    ) -> None:
        self.started.append((tool_use_id, tool_name))

    async def record_tool_completed(
        self,
        tool_name: str,
        tool_use_id: str,
        success: bool,
        output_preview: str | None,
        *,
        changes_nothing: bool = False,
    ) -> None:
        self.completed.append((tool_name, success, output_preview))

    async def record_token_usage(
        self,
        input_tokens: int,
        output_tokens: int,
        cache_creation: int = 0,
        cache_read: int = 0,
        model: str | None = None,
    ) -> None:
        self.usage.append((input_tokens, output_tokens, cache_read, model))

    async def record_session_summary(
        self,
        total_cost_usd: float | None,
        input_tokens: int,
        output_tokens: int,
        cache_creation: int,
        cache_read: int,
        num_turns: int | None,
        duration_ms: int | None,
        totals_are_authoritative: bool = True,
    ) -> None:
        self.summaries.append(_Summary(input_tokens, num_turns, totals_are_authoritative))


class _Workspace:
    last_stream_exit_code = 0
    interrupted = 0

    async def interrupt(self) -> bool:
        self.interrupted += 1
        return True


def _recorded(name: str) -> list[str]:
    return (_FIXTURES / f"{name}.ndjson").read_text().splitlines()


async def _stream(lines: Iterable[str]) -> AsyncIterator[str]:
    for line in lines:
        yield line


async def _run(
    lines: Iterable[str], *, cost_limit: PhaseCostLimit | None = None
) -> tuple[StreamResult, _Collector, _Workspace]:
    collector, workspace = _Collector(), _Workspace()
    processor = AntigravityStreamProcessor(
        tokens=TokenAccumulator(),
        collector=collector,
        controller=None,
        execution_id="exec-1",
        phase_id="p1",
        agent_model="gemini-4-neon-low",
        cost_limit=cost_limit,
    )
    return await processor.process_stream(_stream(lines), workspace), collector, workspace


def _tool_line(state: str, index: int = 7, **step: object) -> str:
    return json.dumps(
        {
            "event": "step_update",
            "step_update": {"step_index": index, "state": state, "step_type": "tool", **step},
        }
    )


async def test_tools_are_recorded_under_the_shared_names_with_their_real_outcome() -> None:
    result, seen, _ = await _run(_recorded("tools_and_failures"))

    assert [(name, ok) for name, ok, _ in seen.completed] == [
        ("Read", True),
        ("Bash", True),
        ("Edit", True),
        ("Bash", False),
        ("Read", False),
    ]
    assert seen.completed[-1][2] == "file does not exist"
    assert [name for _, name in seen.started] == ["Read", "Bash", "Edit", "Bash", "Read"]
    assert len({use_id for use_id, _ in seen.started}) == 5
    # agy ends the failing command DONE; only its output says it exited 3.
    assert seen.commands == [
        ('grep -rn "beta" .', True),
        ('sh -c "echo oops >&2; exit 3"', False),
    ]
    assert result.error_reason is None
    assert result.last_agent_message == "TASK DONE\n"


async def test_every_model_call_is_counted_once_and_priced() -> None:
    result, seen, _ = await _run(_recorded("tools_and_failures"))

    assert len(seen.usage) == 6
    assert {model for *_, model in seen.usage} == {"gemini-4-neon-low"}
    assert (sum(u[0] for u in seen.usage), sum(u[1] for u in seen.usage)) == (29076, 921)
    assert result.reported_usage is not None
    assert result.reported_usage.cache_read == sum(u[2] for u in seen.usage) == 79892
    # (29076 * 3 + 921 * 15 + 79892 * 0.15) / 1M
    assert result.total_cost_usd == pytest.approx(0.1130268)
    assert seen.summaries == [_Summary(29076, num_turns=1, authoritative=True)]
    assert (result.num_turns, result.duration_ms) == (1, 31814)
    assert result.announced_model == "gemini-4-neon-low"
    assert result.leader_native_session_id == "74cd8f51-ce1b-47f7-a1a8-6cf7f28b1ff8"


async def test_a_repeated_line_is_not_billed_or_recorded_twice() -> None:
    lines = _recorded("tools_and_failures")
    _, once, _ = await _run(lines)
    _, twice, _ = await _run([line for line in lines for _ in range(2)])
    assert twice.usage == once.usage
    assert twice.completed == once.completed
    assert twice.started == once.started


async def test_a_cost_limit_stops_the_run_part_way() -> None:
    """The first call costs about USD 0.059, so a limit of 0.05 stops it there."""
    result, seen, workspace = await _run(
        _recorded("tools_and_failures"), cost_limit=PhaseCostLimit(0.05)
    )
    assert result.cost_limit_reason is not None
    assert result.interrupt_requested
    assert workspace.interrupted == 1
    assert len(seen.usage) == 1


async def test_a_call_whose_line_was_lost_still_counts_against_the_limit() -> None:
    lines = _recorded("tools_and_failures")
    assert '"input_tokens":17499' in lines[2]
    result, _, _ = await _run([*lines[:2], *lines[3:]], cost_limit=PhaseCostLimit(0.10))
    assert result.cost_limit_reason is not None


async def test_a_missing_login_is_an_auth_failure() -> None:
    result, seen, _ = await _run(_recorded("not_logged_in"))
    assert UPSTREAM_FAILURES.kind_of(result.error_reason) is UpstreamFailureKind.AUTH
    assert seen.activity == []


async def test_an_interrupted_run_failed_and_keeps_its_usage() -> None:
    result, seen, _ = await _run(_recorded("interrupted"))
    assert result.error_reason == "antigravity reported: interrupted"
    assert [u[:2] for u in seen.usage] == [(17413, 217)]


async def test_a_stream_cut_before_its_result_is_an_estimate_and_a_failure() -> None:
    result, seen, _ = await _run(_recorded("tools_and_failures")[:-1])
    assert result.error_reason == MISSING_RESULT_REASON
    assert result.reported_usage is None
    assert seen.summaries == [_Summary(29076, num_turns=None, authoritative=False)]


@pytest.mark.parametrize("status", ["CANCELED", "WAITING", "SOMETHING_NEW", ""])
async def test_only_success_is_success(status: str) -> None:
    result, _, _ = await _run([json.dumps({"event": "result", "result": {"status": status}})])
    assert result.error_reason is not None


async def test_a_command_that_states_no_exit_status_did_not_succeed() -> None:
    info = {"parameters": {"CommandLine": "make"}, "output": "Running in the background."}
    _, seen, _ = await _run([_tool_line("DONE", tool_name="run_command", tool_info=info)])
    assert seen.commands == [("make", False)]


async def test_an_unknown_tool_or_step_may_have_done_anything() -> None:
    """The fail-safe answers for a restart on another agent: work, and outside."""
    unknown_step = {"step_index": 1, "state": "DONE", "step_type": "teleport"}
    _, seen, _ = await _run(
        [
            _tool_line("ACTIVE", tool_name="deploy_site", tool_info={"parameters": {}}),
            json.dumps({"event": "step_update", "step_update": unknown_step}),
        ]
    )
    assert seen.activity == [(False, True), (False, True)]
    assert seen.started[0][1] == "deploy_site"


async def test_a_step_in_a_shape_we_cannot_read_may_have_done_anything() -> None:
    lines = [
        _tool_line("DONE", tool_name="edit_file", tool_info="new shape"),
        '{"event": "step_update", "step": {"step_type": "tool", "tool_name": "run_command"}}',
        '{"event": "tool_call", "tool_call": {"name": "run_command"}}',
    ]
    _, seen, _ = await _run(lines)
    assert seen.activity == [(False, True)] * 3


@pytest.mark.parametrize("state", [None, "PENDING"])
async def test_a_step_in_no_known_final_state_has_no_outcome_yet(state: str | None) -> None:
    failure = {"error": {"message": "file does not exist"}}
    unclear = _tool_line("ACTIVE", tool_name="edit_file").replace('"ACTIVE"', json.dumps(state))
    lines = [unclear, _tool_line("ERROR", tool_name="edit_file", tool_info=failure)]
    _, seen, _ = await _run(lines)
    assert seen.completed == [("Edit", False, "file does not exist")]


async def test_a_subagent_does_not_speak_for_the_phase() -> None:
    said = {"step_type": "agent_response", "state": "DONE", "text_delta": "I am the helper"}
    lines = _recorded("tools_and_failures")
    helper = {"event": "step_update", "step_update": {**said, "conversation_id": "other"}}
    result, _, _ = await _run([*lines[:-1], json.dumps(helper)])
    assert result.last_agent_message == "TASK DONE\n"


async def test_an_event_that_is_not_valid_json_breaks_the_stream() -> None:
    """It was an event, and what it said is lost: a failure, or work nobody saw.

    This used to count as noise. None of the recorded streams has such a line.
    """
    whole = _recorded("tools_and_failures")
    result, _, _ = await _run([*whole[:3], whole[3][:-5], *whole[4:]])
    assert result.error_reason == BROKEN_STREAM_REASON
    for recording in _FIXTURES.glob("*.ndjson"):
        result, _, _ = await _run(_recorded(recording.stem))
        assert result.error_reason != BROKEN_STREAM_REASON, recording.name


@pytest.mark.parametrize(
    "unreadable",
    [
        '{"event": "result", "result": {"status": "ERROR", "usage": "invalid"}}',
        '{"event": "result", "result": null}',
        '{"event": "result"}',
        '{"event": "result", "step_update": {}}',
        '{"event": "step_update", "step_update": {"usage": "invalid"}}',
        '{"event": "step_update"}',
        '{"event": "init"}',
        '{"event": "init", "init": null}',
        '{"result": {"status": "ERROR"}}',
        '{"event": "result", "result": {"status": "ERROR"}, "result": {"status": "SUCCESS"}}',
        '{"event": "result", "result": {"status": "ERROR", "status": "SUCCESS"}}',
        '{"event": "result", "event": "other"}',
        '{"event": "result", "result": {"status": "SUCCESS", "extra": NaN}}',
        '\ufeff{"event": "result", "result": {"status": "ERROR"}}',
        'a warning{"event": "result", "result": {"status": "ERROR"}}',
        '[{"event": "result", "result": {"status": "ERROR"}}]',
        '\ufeff{"ev\\u0065nt": "result", "result": {"status": "ERROR"}}',
        '{"event": "other", "result": {"status": "ERROR"}}',
        '{"event": "init", "init": {}, "result": {"status": "ERROR"}}',
    ],
)
async def test_a_known_event_in_an_unknown_shape_is_not_hidden_by_a_later_success(
    unreadable: str,
) -> None:
    result, _, _ = await _run([unreadable, *_recorded("tools_and_failures")])
    assert result.error_reason == BROKEN_STREAM_REASON
    result, _, _ = await _run([unreadable])
    assert result.error_reason == BROKEN_STREAM_REASON


async def test_a_later_success_does_not_take_back_a_failed_result() -> None:
    success = _recorded("tools_and_failures")
    result, _, _ = await _run([*_recorded("not_logged_in"), *success, success[-1]])
    assert result.error_reason is not None
    assert "authentication failed" in result.error_reason


async def test_other_text_on_stdout_is_ignored() -> None:
    noise = ["", "warning: something", "[]", '{"event": 3}', '{"event": "other"}']
    result, _, _ = await _run([*noise, *_recorded("tools_and_failures"), *noise])
    assert result.error_reason is None
    assert result.announced_model == "gemini-4-neon-low"
