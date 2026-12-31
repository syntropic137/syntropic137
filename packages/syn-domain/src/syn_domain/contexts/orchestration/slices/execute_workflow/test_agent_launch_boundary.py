"""Where the "an agent ran" fact is allowed to come from (#1047, #1065).

The fact licenses one specific statement to a user - "this session never
started an agent, so there is no log" - so it may only be recorded by
something that can actually tell. These tests pin it to the process boundary:
the agent's own announcement, carried on its stream, consumed by the real
handler and recorded through a real SessionLifecycleManager.

The distinction they exist to hold is between an agent that was *dispatched*
and one that *existed*. Everything between those two - a dead container, a
missing binary, a refused exec - is invisible to anything that watches the
transport rather than the process.

These are the domain half of that boundary, and they take the announcement as
given. That the real `docker exec` transport emits it exactly when a process
was created, and that its own failure diagnostics do not, is the adapter's
half: ``syn-adapters/tests/workspace_backends/agentic/test_agent_launch_evidence.py``
drives the real adapter against real `docker exec` failure shapes to prove it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from syn_domain.contexts.agent_sessions import AgentLaunch
from syn_domain.contexts.orchestration._shared.TodoValueObjects import (
    TodoAction,
    TodoItem,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_launch_observation import (
    announce_as,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.EventStreamProcessor import (
    StreamResult,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.handlers.AgentExecutionHandler import (
    AgentExecutionHandler,
    AgentExecutionResult,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.SessionLifecycleManager import (
    SessionLifecycleManager,
)
from syn_shared.agents import AgentRunner

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

pytestmark = pytest.mark.unit

_PROCESSOR_PATH = (
    "syn_domain.contexts.orchestration.slices.execute_workflow"
    ".handlers.AgentExecutionHandler.EventStreamProcessor"
)

#: What the client prints when the container it was pointed at is gone. It
#: reaches the handler as an ordinary line, because `docker exec` merges its
#: own stderr into the agent's stdout - which is what made "a line arrived"
#: unusable as evidence.
_CLIENT_DIAGNOSTIC = "Error response from daemon: No such container: agentic-ws-abc123"


def _announced(wrapper: str) -> str:
    """What the wrapper announces immediately before ``exec``.

    Built by the same function the adapter builds it with - hand-writing the
    format here is how this fixture would come to assert a contract production
    does not have - and from the name the HANDLER chose, which is the only name
    a real wrapper could announce under. A fixture holding a name of its own
    could still pass while the handler told the transport nothing, and that
    hop is what decides whether any session is ever recorded as launched.
    """
    return announce_as(wrapper)


def _exec_failed(wrapper: str) -> str:
    """What that wrapper shell prints when the announcement it just made was false.

    It arrives on the same stream as agent output, and only the name in front
    of it says which of the two wrote it. The wording after the name is dash's;
    bash words it differently, which is why nothing reads it.
    """
    return f"{wrapper}: 1: exec: /usr/local/bin/claude: not found"


class _ConsumingStreamProcessor:
    """Stream processor double that actually drains the stream.

    A double that ignored its argument would make every one of these tests
    pass without a process ever being simulated, which is the failure mode
    they are here to rule out.
    """

    def __init__(self, **_kwargs: object) -> None:
        self.lines: list[str] = []

    async def process_stream(self, stream: AsyncIterator[str], workspace: object) -> StreamResult:
        del workspace
        async for line in stream:
            self.lines.append(line)
        return StreamResult(
            line_count=len(self.lines),
            interrupt_requested=False,
            interrupt_reason=None,
        )


def _workspace(
    *,
    lines: Callable[[str], list[str]] | None = None,
    raises: bool = False,
    exit_code: int = 0,
) -> MagicMock:
    """A workspace whose stream produces the given lines, or cannot start at all.

    ``lines`` is called with the ``$0`` the handler told this transport to
    announce under, because that is all a real transport has to go on: nothing
    inside the container can produce a name it was never given. A double that
    made its lines up would keep passing after the handler stopped passing the
    name, and every session in production would then report never-started.

    ``exit_code`` is what the process carrying the stream reports afterwards -
    the wrapper shell's own status when it never managed to exec the agent, and
    the agent's own status once it did.
    """

    async def _stream(
        *_args: object, wrapper_name: str | None = None, **_kwargs: object
    ) -> AsyncIterator[str]:
        if raises:
            raise RuntimeError("docker is not installed")
        assert wrapper_name is not None, (
            "the handler must tell the transport which name to announce under; a "
            "transport that was never told cannot be recognised as having started "
            "anything, and every session would report never-started"
        )
        for line in lines(wrapper_name) if lines else []:
            yield line

    workspace = MagicMock()
    workspace.stream = _stream
    workspace.last_stream_exit_code = exit_code
    return workspace


def _session_manager() -> SessionLifecycleManager:
    return SessionLifecycleManager(
        repository=AsyncMock(),
        session_id="sess-1",
        workflow_id="wf-1",
        execution_id="exec-1",
        phase_id="p-1",
        agent_provider="claude",
        agent_model="claude-haiku",
    )


async def _run_phase(
    workspace: MagicMock,
    session_mgr: SessionLifecycleManager,
    processor: type[_ConsumingStreamProcessor] = _ConsumingStreamProcessor,
) -> AgentExecutionResult:
    """Run one phase through the real handler, reporting into ``session_mgr``."""
    with patch(_PROCESSOR_PATH, processor):
        return await AgentExecutionHandler(controller=None).handle(
            todo=TodoItem(
                execution_id="exec-1",
                action=TodoAction.RUN_AGENT,
                phase_id="p-1",
                session_id="sess-1",
            ),
            workspace=workspace,
            agent_env={},
            claude_cmd=["claude", "-p"],
            session_id="sess-1",
            agent_model="claude-haiku",
            timeout_seconds=300,
            runner=AgentRunner.CLAUDE,
            on_launch=session_mgr.mark_launched,
        )


def _launch_of(session_mgr: SessionLifecycleManager) -> AgentLaunch:
    session = session_mgr.session
    assert session is not None
    return session.agent_launch


@pytest.mark.anyio
@pytest.mark.parametrize(
    "lines",
    [[], [_CLIENT_DIAGNOSTIC]],
    ids=["nothing at all", "a client diagnostic"],
)
async def test_a_stream_with_no_announcement_records_no_launch(lines: list[str]) -> None:
    """The break: something arriving on the stream was treated as a process.

    Both of these are a transport reporting its own failure. One says so and
    one does not, and neither ran anything inside the container - so neither
    may license the statement that gets made to a user about a session that
    did not launch.
    """
    session_mgr = _session_manager()
    await session_mgr.start()

    await _run_phase(_workspace(lines=lambda _wrapper: lines), session_mgr)

    assert _launch_of(session_mgr) is AgentLaunch.NOT_LAUNCHED


@pytest.mark.anyio
async def test_a_stream_that_cannot_start_records_no_launch() -> None:
    """Nothing was reached at all, and the failure still has to reach the caller."""
    session_mgr = _session_manager()
    await session_mgr.start()

    with pytest.raises(RuntimeError):
        await _run_phase(_workspace(raises=True), session_mgr)

    assert _launch_of(session_mgr) is AgentLaunch.NOT_LAUNCHED


@pytest.mark.anyio
async def test_an_agent_that_dies_before_printing_anything_still_launched() -> None:
    """The mirror-image error: counting output instead of the process.

    An agent that starts and exits before its first line produces a stream
    carrying nothing but its own announcement, and calling that "never
    started" would be the same false statement in the other direction.
    """
    session_mgr = _session_manager()
    await session_mgr.start()

    await _run_phase(_workspace(lines=lambda w: [_announced(w)]), session_mgr)

    assert _launch_of(session_mgr) is AgentLaunch.LAUNCHED


@pytest.mark.anyio
async def test_a_streaming_agent_is_launched_and_its_output_is_untouched() -> None:
    """Transparent otherwise: every real line reaches the processor, the marker does not.

    The announcement is evidence, not content. Leaving it in the stream would
    hand a line of non-JSON to a JSONL parser on every single phase.
    """
    processors: list[_ConsumingStreamProcessor] = []

    class _Recording(_ConsumingStreamProcessor):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(**kwargs)
            processors.append(self)

    session_mgr = _session_manager()
    await session_mgr.start()

    await _run_phase(
        _workspace(lines=lambda w: [_announced(w), '{"a": 1}', '{"b": 2}']),
        session_mgr,
        processor=_Recording,
    )

    assert _launch_of(session_mgr) is AgentLaunch.LAUNCHED
    assert processors[0].lines == ['{"a": 1}', '{"b": 2}']


@pytest.mark.anyio
@pytest.mark.parametrize("exit_code", [126, 127], ids=["not executable", "not found"])
async def test_an_announcement_the_exec_did_not_follow_records_no_launch(
    exit_code: int,
) -> None:
    """The hop the whole fix hangs on (#1065).

    The wrapper announces immediately before ``exec``, so this stream carries a
    perfectly genuine marker - and then the exec failed, and the shell that
    announced is still there to say so with the status only it can return. The
    handler has to carry that status into the launch fact; a version that
    settled on the marker alone, or that read the status and dropped it before
    the session manager, passes every other test in this file.
    """
    session_mgr = _session_manager()
    await session_mgr.start()

    await _run_phase(
        _workspace(lines=lambda w: [_announced(w), _exec_failed(w)], exit_code=exit_code),
        session_mgr,
    )

    assert _launch_of(session_mgr) is AgentLaunch.NOT_LAUNCHED


@pytest.mark.anyio
async def test_an_agent_that_ran_and_failed_is_still_launched() -> None:
    """The line the retraction must not cross.

    Agents fail. An agent that started, worked and exited non-zero has
    demonstrably existed, and reporting it as never-started is the same false
    statement as #1047, just reached from the other side. Only the two statuses
    that mean the exec itself did not happen retract, and this is not one.
    """
    session_mgr = _session_manager()
    await session_mgr.start()

    await _run_phase(
        _workspace(lines=lambda w: [_announced(w), '{"type": "result"}'], exit_code=1),
        session_mgr,
    )

    assert _launch_of(session_mgr) is AgentLaunch.LAUNCHED


@pytest.mark.anyio
@pytest.mark.parametrize("exit_code", [126, 127], ids=["not executable", "not found"])
async def test_an_agent_that_spoke_and_then_exited_126_or_127_is_still_launched(
    exit_code: int,
) -> None:
    """The other half of the retraction, and where the status alone was not enough (#1065).

    Identical to the failed-exec case above in everything the handler used to
    look at: same announcement, same status. The only difference is that a line
    arrived which the wrapper did not write - and a wrapper that never managed
    to ``exec`` has no agent to write one, so that line is proof the exec
    happened after all.

    Retracting here told a user their session never started an agent that had
    just produced output for them, which is #1047 pointing the other way.
    """
    session_mgr = _session_manager()
    await session_mgr.start()

    await _run_phase(
        _workspace(lines=lambda w: [_announced(w), '{"type": "result"}'], exit_code=exit_code),
        session_mgr,
    )

    assert _launch_of(session_mgr) is AgentLaunch.LAUNCHED


@pytest.mark.anyio
async def test_a_cancelled_phase_keeps_the_launch_its_agent_earned() -> None:
    """The stream nobody drained, which is where deferring the answer could lose it.

    Cancellation breaks out of the processor's loop mid-stream, so the process
    is never waited on and the status still on the workspace belongs to some
    earlier phase - here a failed exec's 127, the worst thing it could be. A
    settle that read it anyway would tell the user this session never started
    an agent that it had just interrupted.
    """
    session_mgr = _session_manager()
    await session_mgr.start()

    class _StopsAtTheFirstLine(_ConsumingStreamProcessor):
        async def process_stream(
            self, stream: AsyncIterator[str], workspace: object
        ) -> StreamResult:
            del workspace
            async for line in stream:
                self.lines.append(line)
                break
            return StreamResult(
                line_count=len(self.lines),
                interrupt_requested=True,
                interrupt_reason="cancelled",
            )

    await _run_phase(
        _workspace(lines=lambda w: [_announced(w), '{"a": 1}', '{"b": 2}'], exit_code=127),
        session_mgr,
        processor=_StopsAtTheFirstLine,
    )

    assert _launch_of(session_mgr) is AgentLaunch.LAUNCHED


@pytest.mark.parametrize(
    "case,expected",
    [
        ("exec_failed", "launch_failed"),
        ("agent_exited_127", "failed"),
        ("transport_silent", "failed"),
        ("agent_silent_127", "failed"),
    ],
)
async def test_invocation_outcome_requires_positive_exec_failure_proof(
    case: str, expected: str
) -> None:
    from syn_domain.contexts.orchestration.slices.execute_workflow.agent_attempts import (
        _invocation_outcome,
    )

    manager = _session_manager()
    await manager.start()
    await manager.prepare_invocation("claude")

    def lines(wrapper: str) -> list[str]:
        if case == "exec_failed":
            return [_announced(wrapper), _exec_failed(wrapper)]
        if case == "agent_silent_127":
            return [_announced(wrapper)]
        if case == "agent_exited_127":
            return [_announced(wrapper), '{"type":"result"}']
        return []

    result = await _run_phase(_workspace(lines=lines, exit_code=127), manager)
    outcome = _invocation_outcome(result)
    await manager.finish_invocation(native_session_id=None, status=outcome)
    assert manager.session is not None
    assert manager.session.invocations[0].status.value == expected
    assert result.launch_failed is (case == "exec_failed")
