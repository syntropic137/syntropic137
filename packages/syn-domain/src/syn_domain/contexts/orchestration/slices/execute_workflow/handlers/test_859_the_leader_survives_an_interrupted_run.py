"""An interrupted run still hands teardown capture its leader id (#859).

The leader id used to be remembered only after the agent RETURNED. A run
cancelled at shutdown, or one whose stream raised, skipped that, so teardown
probed with no expected id and a decoy-only sweep read as CAPTURED with no
backfill. Driven through the REAL handler and the REAL capture service.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import TYPE_CHECKING

import pytest

from syn_adapters.workspace_backends.agentic.capture_status import CaptureState
from syn_adapters.workspace_backends.agentic.session_capture_service import (
    SessionCaptureService,
)
from syn_domain.contexts.orchestration._shared.TodoValueObjects import TodoAction, TodoItem
from syn_domain.contexts.orchestration.domain.aggregate_workspace.value_objects import (
    ExecutionResult,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch_observation import (
    announce_as,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.AgentExecutionHandler import (
    AgentExecutionHandler,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_delegate_import import (
    capture_and_import_phase,
    leader_recorder,
)
from syn_shared.agents import AgentRunner
from syn_shared.settings.session_store import SessionStoreSettings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from syn_adapters.workspace_backends.agentic.capture_probe import WorkspaceExecutor
    from syn_adapters.workspace_backends.agentic.capture_result import AuthoritativeCapture

pytestmark = pytest.mark.unit

_PHASE = "implement"
_STORE = "http://store:8799"
_REAL = "11111111-2222-3333-4444-555555555555"
_DECOY = "99999999-8888-7777-6666-555555555555"

#: A clean, honest sweep of the one transcript left in the spool: the decoy.
_DECOY_SWEEP = json.dumps(
    {
        "schema_version": 2,
        "captured_everything": True,
        "store_url": _STORE,
        "origin": {"environment": "container", "deployment": "syntropic137__dev"},
        "counters": {"discovered": 1, "uploaded": 1, "accepted": 1},
        "sessions": [_DECOY],
    }
)


class _Workspace:
    """Announces the real leader, then the run is interrupted by `interruption`."""

    id = "w-1"
    workspace_id = "w-1"
    execution_id = "e-1"
    last_stream_exit_code = None

    def __init__(self, interruption: BaseException) -> None:
        self._interruption = interruption

    def stream(self, *_args: object, wrapper_name: str, **_kwargs: object) -> AsyncIterator[str]:
        async def gen() -> AsyncIterator[str]:
            # The wrapper's announcement first, as the real transport sends it,
            # so the agent's first line goes through the launch marker.
            yield announce_as(wrapper_name)
            yield json.dumps({"type": "system", "subtype": "init", "session_id": _REAL})
            raise self._interruption

        return gen()

    async def interrupt(self) -> bool:
        return True

    @contextlib.asynccontextmanager
    async def keep_git_credential_fresh(self, **_kwargs: object) -> AsyncIterator[None]:
        yield

    async def execute(
        self,
        _command: list[str],
        *,
        timeout_seconds: int,
        environment: dict[str, str] | None = None,
    ) -> ExecutionResult:
        return ExecutionResult(exit_code=0, success=True, duration_ms=1.0, stdout=_DECOY_SWEEP)


class _KeepVerdict:
    """The real service, keeping the verdict it returns so the test can read it."""

    def __init__(self) -> None:
        self._real = SessionCaptureService(SessionStoreSettings(url=_STORE), "dev", None)
        self.verdict: AuthoritativeCapture | None = None

    async def capture_and_record(
        self, execute: WorkspaceExecutor, **kwargs: object
    ) -> AuthoritativeCapture:
        self.verdict = await self._real.capture_and_record(execute, **kwargs)  # type: ignore[arg-type]
        return self.verdict


async def _cancelled_while_marking_launched() -> None:
    """A mark_launched await cancelled under it, as shutdown or an idle poll does."""
    raise asyncio.CancelledError


@pytest.mark.parametrize(
    ("interruption", "on_launch"),
    [
        (RuntimeError("stream broke"), None),
        (asyncio.CancelledError(), None),
        # The first line is read, then the cancel lands in the launch marker's
        # await BEFORE the line is yielded, so the processor never sees it.
        (RuntimeError("never reached"), _cancelled_while_marking_launched),
    ],
    ids=["exception", "cancellation", "cancelled-in-launch-marker"],
)
async def test_a_decoy_after_an_interrupted_run_is_not_captured(
    interruption: BaseException,
    on_launch: Callable[[], Awaitable[None]] | None,
) -> None:
    workspace = _Workspace(interruption)
    leaders: dict[tuple[str, str], str] = {}
    expected = asyncio.CancelledError if on_launch is not None else type(interruption)

    with pytest.raises(expected):
        await AgentExecutionHandler(controller=None).handle(
            todo=TodoItem(execution_id="e-1", action=TodoAction.RUN_AGENT, phase_id=_PHASE),
            workspace=workspace,  # type: ignore[arg-type]
            agent_env={},
            claude_cmd=["claude"],
            session_id="s-1",
            agent_model="claude-opus-4-20250514",
            timeout_seconds=60,
            runner=AgentRunner.CLAUDE,
            collector=None,
            on_launch=on_launch,
            on_leader=leader_recorder(leaders, workspace, _PHASE),  # type: ignore[arg-type]
        )

    assert leaders == {("e-1", _PHASE): _REAL}

    capture = _KeepVerdict()
    await capture_and_import_phase(
        capture,  # type: ignore[arg-type]
        workspace,  # type: ignore[arg-type]
        session_store=None,
        writer=None,
        leader_native_ids=leaders,
        session_id="s-1",
        phase_id=_PHASE,
    )

    assert capture.verdict is not None
    assert capture.verdict.state is not CaptureState.CAPTURED
    assert capture.verdict.needs_backfill
