"""A review that ran its gates is retried, then falls back, on capacity (#2400).

exec-0faa111e8295 `verify` ran for 3m15s and made 30 tool calls. It fetched and
checked out the PR, read its inputs, ran the tests and wrote a scratch file
under `artifacts/output/`. Then codex reported `Selected model is at capacity`.
`turn.completed` never came, so the session shows 0 tokens. The phase failed
with no retry and no fallback, because both gates asked "did it touch the
workspace", and a review that runs `pytest` always has.

So each case is RAW codex JSONL fed through the real stream processor into the
collector that `run_phase_agent` built. The tool calls follow devops'
description of that session, in the item shape codex emits (`_command`). The
capacity line is agentic-workspace's
`agentic_isolation/tests/fixtures/upstream_failure/codex.jsonl`, line 1.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, cast

import pytest

from syn_domain.contexts.orchestration._shared.TodoValueObjects import TodoAction, TodoItem
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    AgentConfiguration,
    ExecutablePhase,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_attempts import (
    run_phase_agent,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.external_effect import (
    command_reaches_outside,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ObservabilityCollector import (
    ObservabilityCollector,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_runtime import (
    FallbackLaunch,
    PhaseLaunch,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_1344_raw_stream_activity_stops_a_retry import (
    CLAUDE_SUCCEEDS,
    CODEX_AT_CAPACITY_LINE,
    NO_WAITING,
    _codex,
    _codex_item,
    _NeverCancelledWorkspace,
    _RawStreamHandler,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_1825_a_refusal_after_reading_falls_back import (
    _command,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_agent_attempts import (
    started_session_manager,
)
from syn_shared.agents import AgentProvider, AgentRunner

if TYPE_CHECKING:
    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace

pytestmark = pytest.mark.unit

#: What the verify did before codex ran out of capacity: no `turn.completed`.
GATES_RAN: tuple[str, ...] = (
    json.dumps({"type": "thread.started", "thread_id": "th-1"}),
    json.dumps({"type": "turn.started"}),
    *_command(
        "item_1", "/bin/zsh -lc 'git fetch origin pull/2398/head && git checkout FETCH_HEAD'"
    ),
    *_command("item_2", "/bin/zsh -lc 'cat /workspace/artifacts/input/implement.md'"),
    *_command("item_3", "/bin/zsh -lc 'uv run pytest -m unit -q'"),
    _codex_item(
        "item.completed",
        {
            "id": "item_4",
            "type": "file_change",
            "status": "completed",
            "changes": [
                {"path": "/workspace/artifacts/output/test_verify_shapes.py", "kind": "add"}
            ],
        },
    ),
)

#: The capacity fault, as codex emits it: on `error` and again on `turn.failed`.
AT_CAPACITY: tuple[str, ...] = (
    json.dumps(
        {"type": "error", "message": "Selected model is at capacity. Please try a different model."}
    ),
    CODEX_AT_CAPACITY_LINE,
)


async def _run(*before_capacity: str, delivers_repo_changes: bool) -> _RawStreamHandler:
    """A codex phase that declared claude/opus as its fallback, at capacity every time."""
    handler = _RawStreamHandler(
        streams=(*(_codex(*GATES_RAN, *before_capacity, *AT_CAPACITY),) * 3, CLAUDE_SUCCEEDS)
    )
    await run_phase_agent(
        handler=handler,
        todo=TodoItem(
            action=TodoAction.RUN_AGENT, execution_id="exec-1", phase_id="p", session_id="sess-1"
        ),
        phase=ExecutablePhase(
            phase_id="p",
            name="P",
            order=1,
            agent_config=AgentConfiguration(
                provider=AgentProvider.CODEX, model="gpt-sol", timeout_seconds=1
            ),
            prompt_template="review the change",
            timeout_seconds=3600,
            delivers_repo_changes=delivers_repo_changes,
        ),
        launch=PhaseLaunch(
            workspace=cast("ManagedWorkspace", _NeverCancelledWorkspace()),
            agent_env={},
            claude_cmd=["codex", "exec"],
            started_at=datetime.now(UTC),
            session_manager=await started_session_manager(),
            fallback=FallbackLaunch(
                agent=AgentConfiguration(
                    provider=AgentProvider.CLAUDE, model="opus", timeout_seconds=1
                ),
                agent_env={},
                claude_cmd=["claude", "-p"],
            ),
        ),
        session_id="sess-1",
        observability=None,
        retry_policy=NO_WAITING,
    )
    return handler


CODEX, CLAUDE = AgentRunner.CODEX, AgentRunner.CLAUDE


class TestAReviewThatOnlyWorkedInItsWorkspace:
    async def test_is_retried_then_handed_to_its_fallback(self) -> None:
        handler = await _run(delivers_repo_changes=False)

        assert handler.runners == [CODEX, CODEX, CODEX, CLAUDE]


class TestAReviewThatReachedGitHub:
    @pytest.mark.parametrize(
        "effect",
        [
            pytest.param("gh pr comment 2398 --body-file findings.md", id="pr-comment"),
            pytest.param("gh pr review 2398 --approve", id="pr-review"),
            pytest.param("gh api -X POST repos/o/r/issues/1/comments -f body=x", id="api-post"),
            pytest.param("git push origin HEAD", id="git-push"),
        ],
    )
    async def test_is_neither_retried_nor_handed_over(self, effect: str) -> None:
        handler = await _run(
            *_command("item_9", f"/bin/zsh -lc '{effect}'"), delivers_repo_changes=False
        )

        assert handler.runners == [CODEX]

    @pytest.mark.parametrize(
        ("event_type", "reaches"), [("git_push", True), ("git_checkout", False)]
    )
    async def test_a_hook_event_counts_only_when_it_is_a_push(
        self, event_type: str, reaches: bool
    ) -> None:
        """A push run through a script names no `git push`; its hook event does."""
        collector = ObservabilityCollector(
            writer=None,
            session_id="s",
            execution_id="e",
            phase_id="p",
            workspace_id=None,
            requested_model=None,
        )

        await collector.record_hook_event({"event_type": event_type, "context": {}})

        assert collector.reached_outside is reaches


class TestAPhaseThatDeliversRepoChangesIsUnchanged:
    async def test_work_in_its_workspace_still_stops_both(self) -> None:
        handler = await _run(delivers_repo_changes=True)

        assert handler.runners == [CODEX]


@pytest.mark.parametrize(
    ("command", "reaches"),
    [
        ("gh pr view 1 --json body", False),
        ("gh api repos/o/r/pulls/1", False),
        ("gh api -X GET repos/o/r/pulls/1", False),
        ("uv run pytest -m unit -q && git fetch origin", False),
        ("gh api repos/o/r/pulls/1 -f state=closed", True),
        ("gh api --method=PATCH repos/o/r/pulls/1", True),
        ("gh pr merge 1", True),
        ("gh issue comment 1 -b x", True),
        ("gh -R o/r pr view 1", True),
        ("echo 1 | xargs gh pr close", True),
        ("echo $(gh pr edit 1 --title t)", True),
        ("git -c alias.p=push p", True),
        ("gh pr view 'unterminated", True),
    ],
)
def test_what_counts_as_reaching_github(command: str, reaches: bool) -> None:
    assert command_reaches_outside(command) is reaches
