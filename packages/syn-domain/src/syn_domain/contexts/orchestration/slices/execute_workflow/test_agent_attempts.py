"""What `run_phase_agent` hands back, and how many attempts it made getting there (#1303).

`busy_upstream` decides WHETHER a failure earns another attempt and is pinned in
`test_busy_upstream.py`. What is pinned here is everything that happens around
that decision: which attempt's result reaches the caller, which failures never
reach the policy at all, and what is built once versus once per attempt.

The last of those is the easiest to break and the hardest to see. The caller
gets one `AgentExecutionResult` and cannot count the attempts behind it, so a
retry that quietly started a fresh observability collector - losing the Lane-2
records of every attempt but the last, which is what the cost ledger reads -
would leave every assertion about the RESULT still passing.

Two of those "what is built once" facts are budgets rather than objects, and
they are the ones a retry is most likely to spend twice: the phase's DEADLINE,
which every attempt and backoff comes out of, and the question of whether the
attempt that failed had already got somewhere, which is the only thing making
a rerun of the same prompt in the same workspace idempotent. Both are driven
here on a clock the test owns, because a 3600-second budget asserted against
the real clock costs 3600 seconds to assert.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest

from syn_domain.contexts.orchestration._shared.TodoValueObjects import TodoAction, TodoItem
from syn_domain.contexts.orchestration.domain.aggregate_execution.value_objects import (
    AgentConfiguration,
    ExecutablePhase,
)
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import ServedRecipe
from syn_domain.contexts.orchestration.slices.execute_workflow.agent_attempts import (
    run_phase_agent,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.busy_upstream import (
    _MIN_USEFUL_ATTEMPT_SECONDS,
    UpstreamRetryPolicy,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.CodexStreamProcessor import (
    codex_fault_reason,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.invocation_attempt import (
    UnregisteredLaunchError,
)
from syn_domain.contexts.orchestration.slices.execute_workflow.phase_runtime import PhaseLaunch
from syn_domain.contexts.orchestration.slices.execute_workflow.recipe_launch import ServedLaunch
from syn_domain.contexts.orchestration.slices.execute_workflow.SessionLifecycleManager import (
    SessionLifecycleManager,
)
from syn_domain.testing.fake_agent_handler import FakeAgentExecutionHandler
from syn_domain.testing.fake_clock import FakeClock
from syn_domain.testing.fake_session_repository import FakeSessionRepository
from syn_shared.agents import AgentProvider, AgentRunner
from syn_shared.env_constants import (
    ENV_AGENTIC_ATTEMPT_ID,
    ENV_AGENTIC_INVOCATION_ID,
    ENV_SYN_PHASE_DEADLINE,
    ENV_SYN_PHASE_TIMEOUT_SECONDS,
)
from syn_shared.events import UPSTREAM_RETRY

if TYPE_CHECKING:
    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration import AgentExecutionResult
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
    from syn_domain.contexts.orchestration.slices.execute_workflow.processor_types import (
        AgentHandlerProtocol,
        Runner,
    )

# CI selects with `pytest -m unit`; without this the whole module is collected
# by no job and can fail on main behind a green check (#825).
pytestmark = pytest.mark.unit

#: Spelled by the function that spells it in production. A literal would pass
#: this file and miss the real string the day the prefix changed.
AT_CAPACITY = codex_fault_reason("Selected model is at capacity. Please try a different model.")
BAD_LOGIN = "Authentication failed"

#: Zero backoff, real bound. The schedule is asserted in `test_busy_upstream.py`;
#: serving it here would buy nothing and cost 15 seconds per test.
NO_WAITING = UpstreamRetryPolicy(base_delay_seconds=0.0)

#: Long enough that nothing in this file is decided by the deadline unless it
#: says so. `TestOneDeadlineForTheWholePhase` sets its own.
ROOMY_SECONDS = 3600

#: The least budget a SUCCESSOR may be launched into, as `busy_upstream`
#: defines it. Read from the module rather than written as 30 so the boundary
#: cases below stay boundary cases if the floor is ever retuned.
MIN_USEFUL = _MIN_USEFUL_ATTEMPT_SECONDS

#: What the first backoff costs, at production's configured schedule.
FIRST_BACKOFF = UpstreamRetryPolicy().base_delay_seconds


def _at_the_ceiling() -> float:
    """The jitter draw that waits the whole nominal backoff, so a test can name it."""
    return 1.0


@dataclass
class _RecordedAttempt:
    """One call to the agent handler, kept whole so a test can compare attempts."""

    session_id: str
    timeout_seconds: int
    runner: Runner
    collector: ObservabilityCollector | None
    workspace: ManagedWorkspace
    agent_env: dict[str, str]
    cost_limit: PhaseCostLimit | None
    on_leader: object = None


@dataclass
class _RecordingHandler:
    """Delegates to a scripted `FakeAgentExecutionHandler` and keeps every call.

    The fake records the todo and the runner; what is interesting here is the
    rest of the arguments, and specifically whether they are the SAME values
    on attempt three as on attempt one - or, for the timeout, deliberately not.

    An attempt also TAKES time. With `takes_seconds` set it spends that much of
    `clock`, capped at whatever timeout it was granted, which is what a real
    attempt does: the harness is killed at its deadline rather than running
    past it.
    """

    scripted: FakeAgentExecutionHandler
    clock: FakeClock | None = None
    takes_seconds: float = 0.0
    attempts: list[_RecordedAttempt] = field(default_factory=list)

    async def handle(
        self,
        todo: TodoItem,
        workspace: ManagedWorkspace,
        agent_env: dict[str, str],
        claude_cmd: list[str],
        session_id: str,
        agent_model: str | None,
        timeout_seconds: int,
        runner: Runner,
        collector: ObservabilityCollector | None = None,
        on_launch: AgentLaunchObserver | None = None,
        cost_limit: PhaseCostLimit | None = None,
        on_push: PushObserver | None = None,
        on_leader: object = None,
    ) -> AgentExecutionResult:
        self.attempts.append(
            _RecordedAttempt(
                session_id=session_id,
                timeout_seconds=timeout_seconds,
                runner=runner,
                collector=collector,
                workspace=workspace,
                agent_env=agent_env.copy(),
                cost_limit=cost_limit,
                on_leader=on_leader,
            )
        )
        if self.clock is not None and self.takes_seconds:
            self.clock.advance(min(self.takes_seconds, float(timeout_seconds)))
        return await self.scripted.handle(
            todo,
            workspace,
            agent_env,
            claude_cmd,
            session_id,
            agent_model,
            timeout_seconds,
            collector=collector,
            runner=runner,
            on_launch=on_launch,
        )


# pyright verifies the double still matches the real handler's contract.
_: AgentHandlerProtocol = _RecordingHandler(scripted=FakeAgentExecutionHandler.success())


def _phase(
    provider: str = AgentProvider.CLAUDE, timeout_seconds: int = ROOMY_SECONDS
) -> ExecutablePhase:
    return ExecutablePhase(
        phase_id="verify",
        name="Verify",
        order=3,
        agent_config=AgentConfiguration(provider=provider, timeout_seconds=1),
        prompt_template="do the thing",
        timeout_seconds=timeout_seconds,
    )


def _launch() -> PhaseLaunch:
    # The workspace is opaque to this unit - it is forwarded and never read -
    # so a sentinel is the honest double, and identity is what gets asserted.
    return PhaseLaunch(
        workspace=cast("ManagedWorkspace", object()),
        agent_env={"SYN_PHASE": "verify"},
        claude_cmd=["claude", "-p"],
        started_at=datetime.now(UTC),
        session_manager=None,
    )


# Controlled launches refuse to run without durable intent (#1398). Shared by
# the other dispatch tests in this slice.
async def started_session_manager(
    *,
    session_id: str = "sess-1",
    execution_id: str = "exec-1",
    phase_id: str = "verify",
    provider: str = "claude",
    repository: FakeSessionRepository | None = None,
) -> SessionLifecycleManager:
    manager = SessionLifecycleManager(
        repository=repository or FakeSessionRepository(),
        session_id=session_id,
        workflow_id="definition",
        execution_id=execution_id,
        phase_id=phase_id,
        agent_provider=provider,
        agent_model=None,
    )
    await manager.start()
    return manager


@dataclass
class _Observation:
    observation_type: str
    data: dict[str, str | int | None]
    execution_id: str | None
    phase_id: str | None


@dataclass
class _RecordedObservations:
    """An `ObservabilityRecorder` that keeps what it was given."""

    rows: list[_Observation] = field(default_factory=list)

    async def record_observation(
        self,
        session_id: str,
        observation_type: str,
        data: dict[str, str | int | None],
        execution_id: str | None = None,
        phase_id: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        del session_id, workspace_id
        self.rows.append(_Observation(str(observation_type), data, execution_id, phase_id))

    def of(self, observation_type: str) -> list[_Observation]:
        return [row for row in self.rows if row.observation_type == observation_type]


async def _registered(launch: PhaseLaunch) -> PhaseLaunch:
    """Controlled launches need durable intent (#1398); supply it when a test has none."""
    if launch.session_manager is not None:
        return launch
    return replace(launch, session_manager=await started_session_manager())


async def _run(
    handler: _RecordingHandler,
    *,
    phase: ExecutablePhase | None = None,
    launch: PhaseLaunch | None = None,
    retry_policy: UpstreamRetryPolicy = NO_WAITING,
    observability: _RecordedObservations | None = None,
) -> AgentExecutionResult:
    return await run_phase_agent(
        handler=handler,
        todo=TodoItem(
            action=TodoAction.RUN_AGENT,
            execution_id="exec-1",
            phase_id="verify",
            session_id="sess-1",
        ),
        phase=phase or _phase(),
        launch=await _registered(launch or _launch()),
        session_id="sess-1",
        observability=observability,
        retry_policy=retry_policy,
    )


class TestWhoIsToldThatTheAgentStarted:
    async def test_a_recipe_is_told_once_for_each_process(self) -> None:
        """Its record says whether there was an agent, and writing it fails no phase (ADR-081 D7)."""
        told = AsyncMock(side_effect=OSError("the disk is full"))
        launch = replace(
            _launch(), served=ServedLaunch(ServedRecipe("Work.", "/usr/bin", on_launch=told))
        )
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(says="done"),
                ]
            )
        )
        result = await _run(handler, launch=launch)
        assert result.exit_code == 0
        assert told.await_count == len(handler.attempts) == 2


class TestWhichResultTheCallerGets:
    async def test_a_later_attempt_that_succeeds_is_the_one_that_comes_back(self) -> None:
        """The first attempt's non-zero exit must not survive into the result.

        The caller treats whatever it receives as final and raises on a non-zero
        exit code, so returning attempt one here would fail the execution having
        paid for a successful attempt two.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(says="done"),
                ]
            )
        )

        result = await _run(handler)

        assert len(handler.attempts) == 2
        assert result.command.exit_code == 0
        assert result.stream_result.error_reason is None

    async def test_a_spent_budget_comes_back_with_the_reason_the_agent_gave(self) -> None:
        """Not a story about retrying. `_handle_run_agent` puts this string in
        the message an operator reads, so a retry that replaced it with its own
        summary would hide the cause of every exhausted failure."""
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler.failed(exit_code=1, stream_error=AT_CAPACITY)
        )

        result = await _run(handler)

        assert len(handler.attempts) == NO_WAITING.max_attempts == 3
        assert result.command.exit_code == 1
        assert result.stream_result.error_reason == AT_CAPACITY


class TestWhatNeverReachesThePolicy:
    async def test_a_run_that_exited_zero_is_not_attempted_again(self) -> None:
        """Even when it carries a capacity message on its stream.

        `_note_stream_fault` keeps the FIRST fault a harness reports and never
        clears it, so a turn that hit a busy upstream and a process that went on
        to exit zero leave a result with both. The exit code is then the only
        thing standing between a finished phase and two more runs of it, which
        is why the fixture carries the reason that would otherwise qualify - a
        success with `error_reason=None` would pass this test on the policy's
        refusal rather than on the rule under test.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(exit_code=0, stream_error=AT_CAPACITY)
        )

        result = await _run(handler)

        assert len(handler.attempts) == 1
        assert result.command.exit_code == 0

    async def test_a_cancelled_run_is_not_restarted_even_when_the_upstream_was_busy(
        self,
    ) -> None:
        """The ordering rule, and the only case where it is visible.

        A cancelled phase exits non-zero AND can carry a capacity reason, so if
        the interrupt were left to the signature list to sort out, `syn control
        cancel` would be answered by two more attempts at the work the operator
        just stopped.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                interrupt=True, exit_code=1, stream_error=AT_CAPACITY
            )
        )

        result = await _run(handler)

        assert len(handler.attempts) == 1
        assert result.stream_result.interrupt_requested

    async def test_a_failure_the_upstream_did_not_cause_is_not_retried(self) -> None:
        """A login that is not valid fails identically on attempt three, having
        spent the phase's budget three times.

        The reason the POLICY is asked about has to be this attempt's own. Ask
        it about anything else and every failure in the system becomes
        retryable, which is the failure mode that turns one lost phase into
        three.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler.failed(exit_code=1, stream_error=BAD_LOGIN)
        )

        result = await _run(handler)

        assert len(handler.attempts) == 1
        assert result.stream_result.error_reason == BAD_LOGIN


class TestWhatIsBuiltOncePerPhaseAndNotOncePerAttempt:
    async def test_every_attempt_reports_to_the_same_collector(self) -> None:
        """What a failed attempt spent is still spent.

        The collector is the Lane-2 record the cost ledger reads. Building one
        per attempt would leave a run that retried twice reporting only the
        third attempt's usage - understating a real bill, silently, in the one
        direction nobody goes looking.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(handler)

        first = handler.attempts[0].collector
        assert first is not None
        assert len(handler.attempts) == 3
        assert all(attempt.collector is first for attempt in handler.attempts)

    async def test_a_retry_runs_the_same_phase_in_the_same_workspace(self) -> None:
        """Same session, same container. A retry that re-resolved either would
        be a different run wearing the same phase id.

        The BUDGET is the deliberate exception and has its own class below: it
        is the one thing a retry must not get a fresh copy of.
        """
        launch = _launch()
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(handler, phase=_phase(timeout_seconds=1234), launch=launch)

        assert len(handler.attempts) == 2
        assert [a.session_id for a in handler.attempts] == ["sess-1", "sess-1"]
        assert all(a.workspace is launch.workspace for a in handler.attempts)

    async def test_every_attempt_spends_from_the_same_cost_limit(self) -> None:
        """A retry must not get a fresh budget (#1376).

        What attempt one spent before the upstream turned it away is still
        spent. A limit built per attempt would let a phase retried twice cost
        three times its `max_cost_usd`, which is the overspend the limit exists
        to stop.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(handler, phase=replace(_phase(), max_cost_usd=5.0))

        first = handler.attempts[0].cost_limit
        assert first is not None
        assert len(handler.attempts) == 3
        assert all(attempt.cost_limit is first for attempt in handler.attempts)

    async def test_the_launch_leader_observer_reaches_the_handler(self) -> None:
        """#859: without it an interrupted run's leader id never reaches capture."""

        def observer(_announced: str) -> None:
            return None

        handler = _RecordingHandler(scripted=FakeAgentExecutionHandler.success())

        await _run(handler, launch=replace(_launch(), on_leader=observer))

        assert handler.attempts[0].on_leader is observer


class TestTheProviderChoosesTheParser:
    @pytest.mark.parametrize(
        ("provider", "expected"),
        [(AgentProvider.CLAUDE, AgentRunner.CLAUDE), (AgentProvider.CODEX, AgentRunner.CODEX)],
    )
    async def test_the_runner_matches_the_phase_and_survives_a_retry(
        self, provider: str, expected: Runner
    ) -> None:
        """Resolved here now rather than in the processor. A retry handed the
        claude parser to a codex stream would report a phase that ran as one
        that produced nothing parseable."""
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(handler, phase=_phase(provider=provider))

        assert [a.runner for a in handler.attempts] == [expected, expected]


class TestOneDeadlineForTheWholePhase:
    """A phase's configured timeout bounds the WHOLE sequence, not each attempt.

    Every attempt used to be handed `phase.timeout_seconds` again, so the bound
    a phase was configured with was really three times that plus the backoff: a
    3600-second phase could occupy a worker for 10,815 seconds and bill three
    phases' tokens doing it. Nothing in the result said so, because the caller
    receives one result either way.
    """

    async def test_an_attempt_is_given_what_is_left_of_the_phase(self) -> None:
        """Strictly less each time, and by what the last attempt actually spent.

        This is the assertion that fails against a per-attempt timeout, and it
        fails loudly: identical numbers instead of descending ones.
        """
        clock = FakeClock()
        handler = _RecordingHandler(
            clock=clock,
            takes_seconds=600.0,
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            ),
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=3600),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        granted = [a.timeout_seconds for a in handler.attempts]
        first, second = int(FIRST_BACKOFF), int(2 * FIRST_BACKOFF)
        assert granted == [3600, 3600 - 600 - first, 3600 - 1200 - first - second], (
            f"{granted}: each attempt must get the phase's REMAINING seconds - "
            "its own 600s and the backoffs already deducted"
        )

    async def test_the_whole_sequence_fits_inside_the_configured_timeout(self) -> None:
        """Attempts plus backoff, against the number an operator configured.

        The handler here wants more time than the phase has, so it is cut off
        at whatever it was granted - which is what a real harness killed at its
        deadline does. Under a per-attempt timeout this same run spends 7205
        seconds on a 3600-second phase.
        """
        clock = FakeClock()
        handler = _RecordingHandler(
            clock=clock,
            takes_seconds=1_000_000.0,
            scripted=FakeAgentExecutionHandler(
                attempts=[FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY)]
            ),
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=3600),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        assert clock.now <= 3600.0, (
            f"{clock.now}s spent on a 3600s phase across "
            f"{len(handler.attempts)} attempts and {clock.slept} of backoff"
        )

    async def test_a_deadline_with_no_room_left_ends_the_retrying(self) -> None:
        """Attempts remain and the upstream is still busy - and it stops anyway.

        `max_attempts` is 3 and only two are spent. What stopped it is the
        clock: the first attempt used nearly the whole phase, so a third would
        have been launched into a budget too small to start a container in.
        """
        clock = FakeClock()
        handler = _RecordingHandler(
            clock=clock,
            takes_seconds=590.0,
            scripted=FakeAgentExecutionHandler(
                attempts=[FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY)]
            ),
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=600),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        assert len(handler.attempts) == 1, (
            f"{len(handler.attempts)} attempts: a second was launched with "
            f"{600 - clock.now}s of budget left to run it in"
        )
        assert clock.slept == [], "waited out a backoff for an attempt it could not afford"


class TestOnlyALaunchThatNeverStartedIsRetried:
    """A retry re-runs the ORIGINAL prompt against the SAME workspace.

    That is idempotent exactly while the attempt it replaces did nothing. An
    agent that had already edited a file, run a command or pushed a branch
    would do it again from a tree that is no longer the one the prompt was
    written against - and the busy upstream says nothing about whether that
    happened, so the attempt's own record has to.
    """

    async def test_a_busy_upstream_before_any_work_is_retried(self) -> None:
        """The control for the whole class, and the case #1303 is about.

        Without it, every assertion below passes just as well on a change that
        retries nothing at all.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        result = await _run(handler)

        assert len(handler.attempts) == 2
        assert result.command.exit_code == 0

    async def test_a_busy_upstream_after_a_tool_call_is_not_retried(self) -> None:
        """The same reason, the same budget, the same everything but one tool
        call - and it fails, exactly as it did before any of this existed.

        The tool ran against the workspace. Re-running the prompt would run it
        a second time, from a tree it has already changed, and a `git push` or
        a `gh pr create` does not come back the same way twice.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY, uses_tools=["Bash"]),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        result = await _run(handler)

        assert len(handler.attempts) == 1, (
            "An attempt that had already run a tool was re-run from the top."
        )
        assert result.command.exit_code == 1
        assert result.stream_result.error_reason == AT_CAPACITY, (
            "and it fails with the upstream's own reason, unchanged"
        )

    async def test_a_busy_upstream_after_the_agent_spoke_is_not_retried(self) -> None:
        """An assistant turn is work too, even when it called nothing.

        The agent got far enough to answer. A rerun pays for that turn twice
        and throws the first one away, which is the cost this whole module
        exists to avoid paying.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(
                        stream_error=AT_CAPACITY, says="Working on it."
                    ),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        result = await _run(handler)

        assert len(handler.attempts) == 1
        assert result.command.exit_code == 1

    async def test_work_on_an_earlier_attempt_stops_the_later_ones(self) -> None:
        """The rule is about the PHASE, not the attempt in hand.

        Attempt one starts nothing and is retried. Attempt two runs a tool and
        fails busy. Attempt three would be a rerun over attempt two's changes,
        so the bound of 3 is never reached.
        """
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY, uses_tools=["Edit"]),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        result = await _run(handler)

        assert len(handler.attempts) == 2, (
            f"{len(handler.attempts)} attempts: attempt 2 changed the workspace "
            "and attempt 3 re-ran the prompt over it anyway"
        )
        assert result.command.exit_code == 1


class TestNothingIsDispatchedOnAnExpiredDeadline:
    """What the handler is actually CALLED with, once the backoff overslept.

    `test_busy_upstream.py` pins the decision; this pins the dispatch, and they
    are not the same hop. The decision said "go again" and the caller then read
    `seconds_left` for itself and truncated it, so a deadline that expired
    during the wait produced `timeout_seconds=0` - which the workspace provider
    reads as NO timeout (`if not timeout_seconds: return False`), making the
    attempt that should not have run at all the one attempt with no bound.
    """

    async def test_a_backoff_that_overshoots_the_deadline_launches_nothing(self) -> None:
        clock = FakeClock(oversleeps_by=45.0)
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=40),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        assert len(handler.attempts) == 1, (
            f"the wait came back {clock.now - 40:.0f}s past a 40s deadline and a "
            "successor was dispatched anyway"
        )

    async def test_an_overshoot_past_an_hour_long_phase_launches_nothing(self) -> None:
        """The same, at the largest timeout the platform configures, and with
        an attempt that really spent the budget rather than a deadline set
        short enough to expire on its own."""
        clock = FakeClock(oversleeps_by=3600.0)
        handler = _RecordingHandler(
            clock=clock,
            # Leaves exactly enough for the backoff and one useful attempt, so
            # only the overshoot can be what refuses the successor.
            takes_seconds=3600.0 - MIN_USEFUL - FIRST_BACKOFF,
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            ),
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=3600),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        assert len(handler.attempts) == 1
        assert clock.now > 3600.0, "the clock never overshot - the test proves nothing"

    @pytest.mark.parametrize("oversleeps_by", [0.0, 0.5, 30.0, 45.0, 3600.0])
    async def test_no_attempt_is_ever_given_a_timeout_of_zero(self, oversleeps_by: float) -> None:
        """Across every overshoot the cases above single out, and the honest
        clock alongside them.

        Zero is not a short timeout downstream, it is an unbounded one, so this
        is the invariant rather than an assertion about any one path: whatever
        the clock did, every number this module hands a handler still MEANS a
        limit.
        """
        clock = FakeClock(oversleeps_by=oversleeps_by)
        handler = _RecordingHandler(
            clock=clock,
            takes_seconds=25.0,
            scripted=FakeAgentExecutionHandler(
                attempts=[FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY)]
            ),
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=70),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        granted = [a.timeout_seconds for a in handler.attempts]
        assert granted, "nothing was dispatched at all - the invariant is vacuous"
        assert all(t > 0 for t in granted), (
            f"{granted}: a handler was given a falsey timeout, which the workspace "
            "provider reads as no timeout at all"
        )


class TestTheClockMovingBetweenTheDecisionAndTheDispatch:
    """What the handler is given when the clock moves AFTER the retry is approved.

    The oversleep cases above close the gap across the backoff. This closes
    the one after it. The decision to go again and the timeout to go again
    WITH used to be taken from two different readings of the clock: the policy
    rechecked affordability when the wait returned, and this module then read
    `seconds_left` for itself on the dispatch line and truncated it. Every
    reading of a real monotonic clock is later than the one before, so a
    budget approved at exactly the 30-second minimum could be dispatched at 0
    - floored to 1s, which bounds nothing, and past a deadline the recheck had
    just confirmed. The recheck prevented the attempt it was looking at and
    not the attempt that actually ran.

    `FakeClock(drifts_per_reading=...)` charges for every reading, which is
    the only way a test can tell WHICH reading the handler's number came from.
    """

    async def test_a_successor_is_dispatched_with_the_budget_that_was_approved(self) -> None:
        """A drift that puts the next reading exactly on the deadline.

        The post-backoff check sees 30s left and approves. Under the old two
        readings the dispatch line then saw 0 and handed over 1. The handler
        must receive the 30 that was approved.
        """
        clock = FakeClock(drifts_per_reading=MIN_USEFUL)
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=int(MIN_USEFUL * 4)),
            retry_policy=UpstreamRetryPolicy(
                base_delay_seconds=0.0, clock=clock.as_attempt_clock()
            ),
        )

        granted = [a.timeout_seconds for a in handler.attempts]
        assert len(granted) == 2, f"{granted}: the successor was never dispatched"
        assert granted[1] == int(MIN_USEFUL), (
            f"{granted}: the successor was bounded by a reading taken after the one "
            "that approved it, and by then the deadline had passed"
        )

    @pytest.mark.parametrize("drift", [0.0, 0.5, 7.0, MIN_USEFUL, 120.0, 250.0])
    async def test_no_successor_is_ever_dispatched_below_the_minimum(self, drift: float) -> None:
        """The invariant, across drifts that do and do not outrun the deadline.

        Attempt one is excluded on purpose and has its own case below: it runs
        on the budget the phase was configured with, whatever that is. Every
        attempt AFTER it is one this module chose to launch into a partly
        spent deadline, and the minimum is the whole of what makes that choice
        defensible.
        """
        clock = FakeClock(drifts_per_reading=drift)
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                ]
            )
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=1000),
            retry_policy=UpstreamRetryPolicy(
                base_delay_seconds=0.0, clock=clock.as_attempt_clock()
            ),
        )

        granted = [a.timeout_seconds for a in handler.attempts]
        assert len(granted) > 1, f"drift={drift}: nothing was retried - the invariant is vacuous"
        assert all(t >= MIN_USEFUL for t in granted[1:]), (
            f"{granted}: a successor was launched into less than the {MIN_USEFUL}s "
            "a container launch and a harness start need to be worth attempting"
        )

    async def test_a_budget_just_under_the_minimum_when_the_wait_returns_launches_nothing(
        self,
    ) -> None:
        """Half a thousandth of a second short of affordable.

        The forecast before the backoff said exactly the minimum, so nothing
        but the recheck-and-grant can stop this one.
        """
        clock = FakeClock(oversleeps_by=0.001)
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=int(MIN_USEFUL + FIRST_BACKOFF)),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        assert len(handler.attempts) == 1, (
            f"a successor was launched with {MIN_USEFUL - 0.001}s of budget, "
            f"under the {MIN_USEFUL}s minimum"
        )

    async def test_a_phase_configured_below_the_minimum_still_gets_its_one_attempt(self) -> None:
        """ATTEMPT ONE IS NOT SUBJECT TO THE MINIMUM, deliberately.

        The minimum asks whether what is LEFT of a partly spent deadline is
        worth starting another attempt in. Nothing has been spent here: this
        is the phase running at all, on exactly the budget an operator
        configured, and `timeout_seconds` carries no floor - a phase may
        legitimately declare ten seconds. Refusing to dispatch it would fail
        the phase without ever running it, and there would be no agent result
        to report that failure with, so the refusal could only surface as a
        crash where a short run used to be.

        What still holds is that the number means something: never zero.
        """
        clock = FakeClock()
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY)]
            )
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=10),
            # A clock the test owns, so the grant is the configured budget
            # rather than the configured budget minus however long the real
            # one took to be read twice - `int()` truncates, so on a real
            # clock this is 9. That truncation is not what is under test.
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        granted = [a.timeout_seconds for a in handler.attempts]
        assert granted == [10], (
            f"{granted}: a phase configured for 10s was not run on 10s - either it "
            "was refused outright or its budget was rewritten"
        )


@pytest.mark.parametrize("provider", [AgentProvider.CLAUDE, AgentProvider.CODEX])
async def test_retry_dispatch_uses_each_durable_invocation_identity(provider: str) -> None:
    repository = AsyncMock()
    manager = SessionLifecycleManager(
        repository=repository,
        session_id="sess-1",
        workflow_id="definition",
        execution_id="exec-1",
        phase_id="verify",
        agent_provider=provider,
        agent_model=None,
    )
    await manager.start()
    original_env = {
        "SYN_PHASE": "verify",
        ENV_AGENTIC_INVOCATION_ID: "stale-invocation",
        ENV_AGENTIC_ATTEMPT_ID: "stale-attempt",
    }
    launch = replace(_launch(), session_manager=manager, agent_env=original_env)
    handler = _RecordingHandler(
        scripted=FakeAgentExecutionHandler(
            attempts=[
                FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                FakeAgentExecutionHandler.success(says="done"),
            ]
        )
    )
    clock = FakeClock()
    await _run(
        handler,
        phase=_phase(provider),
        launch=launch,
        retry_policy=UpstreamRetryPolicy(clock=clock.as_attempt_clock(), jitter=_at_the_ceiling),
    )
    deadline = (clock.epoch + timedelta(seconds=ROOMY_SECONDS)).isoformat(timespec="seconds")
    assert manager.session is not None
    registrations = manager.session.invocations
    assert len(registrations) == len(handler.attempts) == 2
    assert registrations[0].invocation_id != registrations[1].invocation_id
    assert registrations[0].attempt_id != registrations[1].attempt_id
    for dispatch, registration in zip(handler.attempts, registrations, strict=True):
        assert dispatch.agent_env == {
            "SYN_PHASE": "verify",
            ENV_AGENTIC_INVOCATION_ID: registration.invocation_id,
            ENV_AGENTIC_ATTEMPT_ID: registration.attempt_id,
            ENV_SYN_PHASE_DEADLINE: deadline,
            ENV_SYN_PHASE_TIMEOUT_SECONDS: str(ROOMY_SECONDS),
        }
    assert original_env[ENV_AGENTIC_INVOCATION_ID] == "stale-invocation"
    assert original_env[ENV_AGENTIC_ATTEMPT_ID] == "stale-attempt"


async def test_unregistered_dispatch_is_refused_and_cannot_inherit_invocation_identity() -> None:
    """No durable intent, no launch (#1398): stale inherited IDs never reach a process."""
    handler = _RecordingHandler(scripted=FakeAgentExecutionHandler.success())
    launch = replace(
        _launch(),
        agent_env={
            "SYN_PHASE": "verify",
            ENV_AGENTIC_INVOCATION_ID: "stale-invocation",
            ENV_AGENTIC_ATTEMPT_ID: "stale-attempt",
        },
    )
    with pytest.raises(UnregisteredLaunchError):
        await run_phase_agent(
            handler=handler,
            todo=TodoItem(
                action=TodoAction.RUN_AGENT,
                execution_id="exec-1",
                phase_id="verify",
                session_id="sess-1",
            ),
            phase=_phase(),
            launch=launch,
            session_id="sess-1",
            observability=None,
            retry_policy=NO_WAITING,
        )
    assert handler.attempts == []
    await _run(handler, launch=launch)
    env = handler.attempts[0].agent_env
    assert env[ENV_AGENTIC_INVOCATION_ID] != "stale-invocation"
    assert env[ENV_AGENTIC_ATTEMPT_ID] != "stale-attempt"


async def test_failed_registration_prevents_handler_dispatch() -> None:
    repository = AsyncMock()
    manager = SessionLifecycleManager(
        repository=repository,
        session_id="sess-1",
        workflow_id="definition",
        execution_id="exec-1",
        phase_id="verify",
        agent_provider="claude",
        agent_model=None,
    )
    await manager.start()
    repository.save.side_effect = ConnectionError("unavailable")
    handler = _RecordingHandler(scripted=FakeAgentExecutionHandler.success())
    with pytest.raises(ConnectionError, match="unavailable"):
        await _run(handler, launch=replace(_launch(), session_manager=manager))
    assert handler.attempts == []


class TestTheAgentIsToldItsDeadline:
    """#1546: phases died at exit 124 holding finished work they never pushed.

    The agent cannot see a clock, so it is told the deadline in its
    environment. The value that matters is the one the agent RECEIVES, so these
    read the env each attempt was dispatched with, not the object that built it.
    """

    async def test_the_deadline_is_phase_start_plus_the_phase_timeout(self) -> None:
        clock = FakeClock(now=120.0)
        handler = _RecordingHandler(scripted=FakeAgentExecutionHandler.success())

        await _run(
            handler,
            phase=_phase(timeout_seconds=5400),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        (attempt,) = handler.attempts
        start = clock.epoch + timedelta(seconds=120)
        assert attempt.agent_env[ENV_SYN_PHASE_DEADLINE] == (
            (start + timedelta(seconds=5400)).isoformat(timespec="seconds")
        )
        assert attempt.agent_env[ENV_SYN_PHASE_TIMEOUT_SECONDS] == "5400"
        assert attempt.agent_env["SYN_PHASE"] == "verify", "the launch env must survive"

    async def test_a_phase_without_its_own_timeout_is_told_its_agents(self) -> None:
        """The fallback branch: the deadline is the budget the kill uses, 1800 here."""
        clock = FakeClock()
        handler = _RecordingHandler(scripted=FakeAgentExecutionHandler.success())
        phase = replace(
            _phase(),
            timeout_seconds=None,
            agent_config=AgentConfiguration(timeout_seconds=1800),
        )

        await _run(
            handler,
            phase=phase,
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        (attempt,) = handler.attempts
        assert attempt.timeout_seconds == 1800
        assert attempt.agent_env[ENV_SYN_PHASE_TIMEOUT_SECONDS] == "1800"
        assert attempt.agent_env[ENV_SYN_PHASE_DEADLINE] == (
            (clock.epoch + timedelta(seconds=1800)).isoformat(timespec="seconds")
        )

    async def test_a_retry_is_told_the_same_deadline_not_a_fresh_one(self) -> None:
        clock = FakeClock()
        handler = _RecordingHandler(
            clock=clock,
            takes_seconds=600.0,
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            ),
        )

        await _run(
            handler,
            phase=_phase(timeout_seconds=3600),
            retry_policy=UpstreamRetryPolicy(
                clock=clock.as_attempt_clock(), jitter=_at_the_ceiling
            ),
        )

        first, second = handler.attempts
        assert second.timeout_seconds < first.timeout_seconds, "the retry spent budget"
        assert first.agent_env[ENV_SYN_PHASE_DEADLINE] == second.agent_env[ENV_SYN_PHASE_DEADLINE]
        assert second.agent_env[ENV_SYN_PHASE_DEADLINE] == (
            (clock.epoch + timedelta(seconds=3600)).isoformat(timespec="seconds")
        )


class TestEachRetryIsCountedAgainstItsProvider:
    """#1882: quota pressure is visible per provider and model, in Lane 2."""

    async def test_two_busy_attempts_then_success_record_two_retries(self) -> None:
        observations = _RecordedObservations()
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )
        agent = AgentConfiguration(provider="codex", model="gpt-5.5-codex")

        result = await _run(
            handler, phase=replace(_phase(), agent_config=agent), observability=observations
        )

        assert result.exit_code == 0
        retries = observations.of(UPSTREAM_RETRY)
        assert [row.data for row in retries] == [
            {
                "provider": "codex",
                "requested_model": "gpt-5.5-codex",
                "upstream_kind": "capacity",
                "attempt": 2,
            },
            {
                "provider": "codex",
                "requested_model": "gpt-5.5-codex",
                "upstream_kind": "capacity",
                "attempt": 3,
            },
        ]
        assert {(row.execution_id, row.phase_id) for row in retries} == {("exec-1", "verify")}

    async def test_a_failure_that_is_not_retried_records_no_retry(self) -> None:
        observations = _RecordedObservations()
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[FakeAgentExecutionHandler.failed(stream_error=BAD_LOGIN)]
            )
        )

        await _run(handler, observability=observations)

        assert observations.of(UPSTREAM_RETRY) == []


@dataclass
class _SlowObservations(_RecordedObservations):
    """A telemetry store whose every write takes ``takes_seconds`` of ``clock``."""

    clock: FakeClock = field(default_factory=FakeClock)
    takes_seconds: float = 0.0

    async def record_observation(
        self,
        session_id: str,
        observation_type: str,
        data: dict[str, str | int | None],
        execution_id: str | None = None,
        phase_id: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        self.clock.advance(self.takes_seconds)
        await super().record_observation(
            session_id, observation_type, data, execution_id, phase_id, workspace_id
        )


class TestTelemetryCannotSpendAGrantedBudget:
    """A retry row is written where no grant is waiting on it (#1882, verify finding 1).

    The row used to be awaited after `wait_before_retry` had granted the
    successor its timeout and before that successor was dispatched. A slow
    store spent the budget the grant still claimed, so the successor started
    after the phase's deadline on a timeout computed before it.
    """

    async def test_a_recorder_that_eats_the_budget_dispatches_nothing_past_the_deadline(
        self,
    ) -> None:
        deadline = 120.0
        clock = FakeClock()
        observations = _SlowObservations(clock=clock, takes_seconds=deadline)
        started: list[float] = []
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY),
                    FakeAgentExecutionHandler.success(),
                ]
            )
        )
        real_handle = handler.handle

        async def timed_handle(*args: object, **kwargs: object) -> AgentExecutionResult:
            started.append(clock.now)
            return await real_handle(*args, **kwargs)  # type: ignore[arg-type]

        handler.handle = timed_handle  # type: ignore[method-assign]

        result = await _run(
            handler,
            phase=_phase(timeout_seconds=int(deadline)),
            retry_policy=UpstreamRetryPolicy(
                base_delay_seconds=0.0, clock=clock.as_attempt_clock()
            ),
            observability=observations,
        )

        granted = [a.timeout_seconds for a in handler.attempts]
        assert all(
            start + timeout <= deadline for start, timeout in zip(started, granted, strict=True)
        ), f"dispatched at {started} with {granted}: an attempt outlived the {deadline}s deadline"
        assert len(started) == 2, f"{started}: a successor ran on a budget the recorder spent"
        assert result.stream_result.error_reason == AT_CAPACITY


class TestTheBoundIsReadFromTheDurableRecord:
    """Rebuilding the runner for the same phase does not replenish its attempts.

    `PhaseAttempts` used to count from 1 on every `run_phase_agent`, so a
    runner reconstructed for the same session launched another
    `max_attempts` (#1882, verify finding 2). The count now starts from the
    session's durable invocation registrations.
    """

    async def test_a_rebuilt_runner_gets_no_retries_the_phase_already_spent(self) -> None:
        manager = await started_session_manager()
        launch = replace(_launch(), session_manager=manager)
        launches: list[int] = []
        for _ in range(2):
            handler = _RecordingHandler(
                scripted=FakeAgentExecutionHandler(
                    attempts=[FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY)] * 3
                )
            )
            result = await _run(handler, launch=launch)
            launches.append(len(handler.attempts))
            assert result.stream_result.error_reason == AT_CAPACITY

        max_attempts = NO_WAITING.max_attempts
        assert launches == [max_attempts, 1], (
            f"{launches}: the rebuilt runner retried attempts the phase had already spent"
        )
        assert manager.session is not None
        assert len(manager.session.invocations) == max_attempts + 1

    async def test_the_first_runner_still_gets_its_full_bound(self) -> None:
        """The control: a fresh session is not starved by the durable count."""
        handler = _RecordingHandler(
            scripted=FakeAgentExecutionHandler(
                attempts=[FakeAgentExecutionHandler.failed(stream_error=AT_CAPACITY)] * 3
            )
        )

        await _run(
            handler, launch=replace(_launch(), session_manager=await started_session_manager())
        )

        assert len(handler.attempts) == NO_WAITING.max_attempts
