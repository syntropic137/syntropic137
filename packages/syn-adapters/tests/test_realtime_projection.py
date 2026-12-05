"""Tests for the RealTimeProjection.

Tests verify that:
1. Connections can be registered/unregistered
2. Events are broadcast to connected SSE queues
3. Terminal sentinel is enqueued correctly
"""

from __future__ import annotations

import asyncio

import pytest

from syn_adapters.projections.realtime import (
    RealTimeProjection,
    SSEEventFrame,
    SSEQueue,
    get_realtime_projection,
    reset_realtime_projection,
)


@pytest.fixture
def projection() -> RealTimeProjection:
    """Create a fresh RealTimeProjection instance."""
    reset_realtime_projection()
    return RealTimeProjection()


@pytest.mark.unit
class TestRealTimeProjectionConnection:
    """Test connection management."""

    @pytest.mark.asyncio
    async def test_connect(self, projection: RealTimeProjection) -> None:
        """Test registering an SSE subscriber returns a queue."""
        queue = await projection.connect("exec-1")

        assert isinstance(queue, asyncio.Queue)
        assert projection.execution_count == 1
        assert projection.connection_count == 1

    @pytest.mark.asyncio
    async def test_connect_multiple(self, projection: RealTimeProjection) -> None:
        """Test registering multiple subscribers for the same channel."""
        q1 = await projection.connect("exec-1")
        q2 = await projection.connect("exec-1")

        assert q1 is not q2
        assert projection.execution_count == 1
        assert projection.connection_count == 2

    @pytest.mark.asyncio
    async def test_connect_different_executions(self, projection: RealTimeProjection) -> None:
        """Test subscribers on different channels are tracked separately."""
        await projection.connect("exec-1")
        await projection.connect("exec-2")

        assert projection.execution_count == 2
        assert projection.connection_count == 2

    @pytest.mark.asyncio
    async def test_disconnect(self, projection: RealTimeProjection) -> None:
        """Test unregistering a subscriber queue."""
        queue = await projection.connect("exec-1")
        await projection.disconnect("exec-1", queue)

        assert projection.execution_count == 0
        assert projection.connection_count == 0

    @pytest.mark.asyncio
    async def test_disconnect_partial(self, projection: RealTimeProjection) -> None:
        """Test disconnecting one of multiple subscribers."""
        q1 = await projection.connect("exec-1")
        await projection.connect("exec-1")
        await projection.disconnect("exec-1", q1)

        assert projection.execution_count == 1
        assert projection.connection_count == 1


@pytest.mark.unit
class TestRealTimeProjectionBroadcast:
    """Test event broadcasting."""

    @pytest.mark.asyncio
    async def test_broadcast_delivers_frame(self, projection: RealTimeProjection) -> None:
        """Test that broadcast puts a typed SSEEventFrame on the queue."""
        queue = await projection.connect("exec-1")
        await projection.broadcast("exec-1", "TestEvent", {"key": "value"})

        assert queue.qsize() == 1
        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.type == "event"
        assert frame.event_type == "TestEvent"
        assert frame.data == {"key": "value"}
        assert frame.timestamp

    @pytest.mark.asyncio
    async def test_broadcast_no_connections(self, projection: RealTimeProjection) -> None:
        """Test broadcasting when no subscribers exist does not raise."""
        await projection.broadcast("exec-1", "TestEvent", {"key": "value"})

    @pytest.mark.asyncio
    async def test_broadcast_to_multiple_subscribers(self, projection: RealTimeProjection) -> None:
        """Test broadcast reaches all subscribers on the channel."""
        q1 = await projection.connect("exec-1")
        q2 = await projection.connect("exec-1")
        await projection.broadcast("exec-1", "TestEvent", {"key": "value"})

        assert q1.qsize() == 1
        assert q2.qsize() == 1

    @pytest.mark.asyncio
    async def test_broadcast_only_to_matching_channel(self, projection: RealTimeProjection) -> None:
        """Test that broadcasts do not cross channels."""
        q1 = await projection.connect("exec-1")
        q2 = await projection.connect("exec-2")
        await projection.broadcast("exec-1", "TestEvent", {"key": "value"})

        assert q1.qsize() == 1
        assert q2.qsize() == 0

    @pytest.mark.asyncio
    async def test_broadcast_terminal_enqueues_sentinel(
        self, projection: RealTimeProjection
    ) -> None:
        """Test that terminal=True enqueues the frame then a None sentinel."""
        queue: SSEQueue = await projection.connect("exec-1")
        await projection.broadcast("exec-1", "WorkflowCompleted", {}, terminal=True)

        assert queue.qsize() == 2  # frame + sentinel

        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.type == "terminal"

        sentinel = await queue.get()
        assert sentinel is None

    @pytest.mark.asyncio
    async def test_broadcast_non_terminal_no_sentinel(self, projection: RealTimeProjection) -> None:
        """Test that non-terminal broadcasts do not enqueue a sentinel."""
        queue: SSEQueue = await projection.connect("exec-1")
        await projection.broadcast("exec-1", "PhaseStarted", {})

        assert queue.qsize() == 1
        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.type == "event"


@pytest.mark.unit
class TestRealTimeProjectionEventHandlers:
    """Test domain event handlers."""

    @pytest.mark.asyncio
    async def test_on_workflow_execution_started(self, projection: RealTimeProjection) -> None:
        """Test handling WorkflowExecutionStarted event."""
        queue = await projection.connect("exec-1")
        await projection.on_workflow_execution_started(
            {"execution_id": "exec-1", "workflow_id": "wf-1"}
        )

        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.event_type == "WorkflowExecutionStarted"

    @pytest.mark.asyncio
    async def test_on_phase_started(self, projection: RealTimeProjection) -> None:
        """Test handling PhaseStarted event."""
        queue = await projection.connect("exec-1")
        await projection.on_phase_started({"execution_id": "exec-1", "phase_id": "phase-1"})

        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.event_type == "PhaseStarted"

    @pytest.mark.asyncio
    async def test_on_operation_recorded(self, projection: RealTimeProjection) -> None:
        """Test handling OperationRecorded event."""
        queue = await projection.connect("exec-1")
        await projection.on_operation_recorded(
            {"execution_id": "exec-1", "operation_type": "tool_completed", "tool_name": "Read"}
        )

        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.event_type == "OperationRecorded"

    @pytest.mark.asyncio
    async def test_on_workflow_completed_is_terminal(self, projection: RealTimeProjection) -> None:
        """Test that WorkflowCompleted sends a terminal frame + sentinel."""
        queue: SSEQueue = await projection.connect("exec-1")
        await projection.on_workflow_completed({"execution_id": "exec-1"})

        frame = await queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.type == "terminal"
        assert frame.event_type == "WorkflowCompleted"

        sentinel = await queue.get()
        assert sentinel is None

    @pytest.mark.asyncio
    async def test_event_without_execution_id_is_ignored(
        self, projection: RealTimeProjection
    ) -> None:
        """Test that events without execution_id are silently dropped."""
        queue = await projection.connect("exec-1")
        await projection.on_phase_started({"phase_id": "phase-1"})  # no execution_id

        assert queue.qsize() == 0

    @pytest.mark.asyncio
    async def test_on_session_started_broadcasts_per_execution_and_global(
        self, projection: RealTimeProjection
    ) -> None:
        """SessionStarted reaches both the per-execution channel and global activity feed.

        See: docs/adrs/ADR-064-observability-monitor-ui.md
        """
        exec_queue = await projection.connect("exec-1")
        activity_queue = await projection.connect("_activity_")

        payload: dict[str, object] = {
            "execution_id": "exec-1",
            "session_id": "session-1",
            "agent_provider": "claude",
        }
        await projection.on_session_started(payload)  # type: ignore[arg-type]

        exec_frame = await exec_queue.get()
        activity_frame = await activity_queue.get()
        assert isinstance(exec_frame, SSEEventFrame)
        assert isinstance(activity_frame, SSEEventFrame)
        assert exec_frame.event_type == "SessionStarted"
        assert activity_frame.event_type == "SessionStarted"
        assert activity_frame.execution_id is None
        assert exec_frame.execution_id == "exec-1"

    @pytest.mark.asyncio
    async def test_on_session_completed_broadcasts_per_execution_and_global(
        self, projection: RealTimeProjection
    ) -> None:
        """SessionCompleted reaches both per-execution and global activity feed."""
        exec_queue = await projection.connect("exec-1")
        activity_queue = await projection.connect("_activity_")

        payload: dict[str, object] = {
            "execution_id": "exec-1",
            "session_id": "session-1",
            "total_cost_usd": "0.04",
        }
        await projection.on_session_completed(payload)  # type: ignore[arg-type]

        exec_frame = await exec_queue.get()
        activity_frame = await activity_queue.get()
        assert isinstance(exec_frame, SSEEventFrame)
        assert isinstance(activity_frame, SSEEventFrame)
        assert exec_frame.event_type == "SessionCompleted"
        assert activity_frame.event_type == "SessionCompleted"

    @pytest.mark.asyncio
    async def test_on_session_started_without_execution_id_still_broadcasts_global(
        self, projection: RealTimeProjection
    ) -> None:
        """Even if execution_id is missing, the global feed receives the session event."""
        activity_queue = await projection.connect("_activity_")

        await projection.on_session_started({"session_id": "session-1"})  # type: ignore[arg-type]

        frame = await activity_queue.get()
        assert isinstance(frame, SSEEventFrame)
        assert frame.event_type == "SessionStarted"


@pytest.mark.unit
class TestSingleton:
    """Test singleton behavior."""

    def test_get_realtime_projection_singleton(self) -> None:
        """Test that get_realtime_projection returns the same instance."""
        reset_realtime_projection()
        p1 = get_realtime_projection()
        p2 = get_realtime_projection()
        assert p1 is p2

    def test_reset_clears_singleton(self) -> None:
        """Test that reset_realtime_projection returns a new instance."""
        p1 = get_realtime_projection()
        reset_realtime_projection()
        p2 = get_realtime_projection()
        assert p1 is not p2


@pytest.mark.unit
class TestCancellationReachesTheActivityFeed:
    """A cancel is the only event a cancelled run records (#1924).

    It has to travel the production path - coordinator adapter, projection
    handler, global channel - or a connected execution list keeps showing the
    run as running until something unrelated refreshes it.
    """

    @pytest.mark.asyncio
    async def test_execution_cancelled_is_broadcast_on_activity_and_ends_the_run_stream(
        self, projection: RealTimeProjection
    ) -> None:
        from datetime import UTC, datetime

        from event_sourcing import EventEnvelope, EventMetadata, MemoryCheckpointStore

        from syn_adapters.subscriptions.realtime_adapter import RealTimeProjectionAdapter
        from syn_domain.contexts.orchestration.domain.events.ExecutionCancelledEvent import (
            ExecutionCancelledEvent,
        )

        adapter = RealTimeProjectionAdapter(projection)
        subscribed = adapter.get_subscribed_event_types()
        assert subscribed is not None
        assert "ExecutionCancelled" in subscribed

        activity: SSEQueue = await projection.connect("_activity_")
        run: SSEQueue = await projection.connect("exec-1")
        event = ExecutionCancelledEvent(
            workflow_id="wf-1",
            execution_id="exec-1",
            phase_id="phase-1",
            cancelled_at=datetime.now(UTC),
        )
        envelope = EventEnvelope(
            event=event,
            metadata=EventMetadata(
                event_type="ExecutionCancelled",
                aggregate_id="exec-1",
                aggregate_type="WorkflowExecution",
                aggregate_nonce=2,
                global_nonce=7,
            ),
        )
        await adapter.handle_event(envelope, MemoryCheckpointStore())

        frame = activity.get_nowait()
        assert isinstance(frame, SSEEventFrame)
        assert frame.event_type == "ExecutionCancelled"
        assert frame.data["execution_id"] == "exec-1"

        terminal = run.get_nowait()
        assert isinstance(terminal, SSEEventFrame)
        assert terminal.type == "terminal"
        assert run.get_nowait() is None


@pytest.mark.unit
class TestInterruptionEndsTheRunStream:
    """An interrupted run never transitions again (#1871).

    Dispatched through the coordinator, so the adapter's subscription filter
    is on the path: an event type it does not subscribe to never reaches the
    handler, and the watcher of that execution waits forever.
    """

    @pytest.mark.asyncio
    async def test_workflow_interrupted_closes_only_its_run_stream_and_reaches_activity(
        self, projection: RealTimeProjection
    ) -> None:
        from datetime import UTC, datetime
        from unittest.mock import MagicMock

        from event_sourcing import (
            EventEnvelope,
            EventMetadata,
            MemoryCheckpointStore,
            SubscriptionCoordinator,
        )

        from syn_adapters.subscriptions.realtime_adapter import RealTimeProjectionAdapter
        from syn_domain.contexts.orchestration.domain.events.WorkflowInterruptedEvent import (
            WorkflowInterruptedEvent,
        )

        coordinator = SubscriptionCoordinator(
            MagicMock(), MemoryCheckpointStore(), [RealTimeProjectionAdapter(projection)]
        )
        activity: SSEQueue = await projection.connect("_activity_")
        run: SSEQueue = await projection.connect("exec-1")
        other: SSEQueue = await projection.connect("exec-2")
        event = WorkflowInterruptedEvent(
            workflow_id="wf-1",
            execution_id="exec-1",
            phase_id="phase-1",
            interrupted_at=datetime.now(UTC),
            reason="shutdown",
        )
        envelope = EventEnvelope(
            event=event,
            metadata=EventMetadata(
                event_type="WorkflowInterrupted",
                aggregate_id="exec-1",
                aggregate_type="WorkflowExecution",
                aggregate_nonce=3,
                global_nonce=9,
            ),
        )
        await coordinator.dispatch_event(envelope)

        frame = run.get_nowait()
        assert isinstance(frame, SSEEventFrame)
        assert frame.event_type == "WorkflowInterrupted"
        assert frame.type == "terminal"
        assert frame.data["reason"] == "shutdown"
        assert run.get_nowait() is None

        global_frame = activity.get_nowait()
        assert isinstance(global_frame, SSEEventFrame)
        assert global_frame.event_type == "WorkflowInterrupted"
        assert global_frame.data["execution_id"] == "exec-1"
        assert activity.empty()

        assert other.empty()
