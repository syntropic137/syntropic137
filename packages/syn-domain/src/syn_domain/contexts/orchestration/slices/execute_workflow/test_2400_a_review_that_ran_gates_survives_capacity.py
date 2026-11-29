"""A review that ran its gates is retried, then falls back, on capacity (#2400).

The tool calls follow devops' description of exec-0faa111e8295 `verify`, with no
`turn.completed`; the capacity line is agentic-workspace's
`agentic_isolation/tests/fixtures/upstream_failure/codex.jsonl`, line 1.
"""

from __future__ import annotations

import json
import shlex

import pytest

from syn_domain.contexts.orchestration.slices.execute_workflow.external_effect import (
    command_reaches_outside,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.ObservabilityCollector import (
    ObservabilityCollector,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_1344_raw_stream_activity_stops_a_retry import (
    CLAUDE_SUCCEEDS,
    CODEX_AT_CAPACITY_LINE,
    _codex,
    _codex_item,
    _RawStreamHandler,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.test_1825_a_refusal_after_reading_falls_back import (
    _command,
    drive_codex_with_claude_fallback,
)
from syn_shared.agents import AgentRunner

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
    _codex_item("item.completed", {"id": "item_4", "type": "file_change", "changes": []}),
)


async def _run(*before_capacity: str, delivers_repo_changes: bool) -> _RawStreamHandler:
    """A codex phase that declared claude/opus as its fallback, at capacity every time."""
    at_capacity = _codex(*GATES_RAN, *before_capacity, CODEX_AT_CAPACITY_LINE)
    handler = _RawStreamHandler(streams=(at_capacity, at_capacity, at_capacity, CLAUDE_SUCCEEDS))
    await drive_codex_with_claude_fallback(handler, delivers_repo_changes=delivers_repo_changes)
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
            pytest.param("g'it' pu'sh' origin HEAD", id="quoted-git-push"),
            pytest.param("g'h' pr create --title=x --body=y", id="quoted-pr-create"),
            pytest.param("g\\h pr create --title=x --body=y", id="escaped-pr-create"),
            pytest.param("gh pr view $(gh pr comment 1 --body=x)", id="nested-comment"),
            pytest.param("gh pr view `gh pr create --title=x`", id="backtick-create"),
            pytest.param("$'\\x67h' pr comment 1 --body=x", id="ansi-c-quoted"),
        ],
    )
    async def test_is_neither_retried_nor_handed_over(self, effect: str) -> None:
        wrapped = shlex.join(["/bin/zsh", "-lc", effect])
        handler = await _run(*_command("item_9", wrapped), delivers_repo_changes=False)

        assert handler.runners == [CODEX]

    @pytest.mark.parametrize(
        ("event_type", "reaches"), [("git_push", True), ("git_checkout", False)]
    )
    async def test_a_hook_event_counts_only_when_it_is_a_push(
        self, event_type: str, reaches: bool
    ) -> None:
        """A push run through a script names no `git push`; its hook event does."""
        collector = ObservabilityCollector(None, "s", "e", "p", None, None)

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
        ("uv run pytest -m unit -q && git fetch origin", False),
        ("gh api repos/o/r/pulls/1 -f state=closed", True),
        ("gh api -X GET repos/o/r/pulls/1", True),
        ("/usr/bin/gh pr close 1", True),
        ("gh issue comment 1 -b x", True),
        ("cat x && g'h' issue comment 1 -b x", True),
        ("echo 1 | xargs gh pr close", True),
        ("git -c alias.p=push p", True),
        ("gh pr view 'unterminated", True),
        ("cat $(pwd)/report.md && uv run pytest -q", False),
    ],
)
def test_what_counts_as_reaching_github(command: str, reaches: bool) -> None:
    assert command_reaches_outside(command) is reaches
