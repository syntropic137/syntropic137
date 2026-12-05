"""Observability store for persisting collected events.

Routes events to TimescaleDB via syn-adapters (AgentEventStore + EventBuffer).
Replaces the original gRPC-based EventStoreProtocol which used domain event
store concepts (aggregate_id, version) that are wrong for observability data.

See: ADR-026 (observability → TimescaleDB), ADR-013 (no in-memory in production)
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

if TYPE_CHECKING:
    from syn_adapters.events.buffer import EventBuffer
    from syn_adapters.events.store import AgentEventStore
    from syn_collector.events.types import CollectedEvent

logger = logging.getLogger(__name__)


@runtime_checkable
class ObservabilityStoreProtocol(Protocol):
    """Protocol for observability event storage."""

    async def write_event(self, event: CollectedEvent) -> None:
        """Write a single event to the store."""
        ...

    async def write_batch(self, events: list[CollectedEvent]) -> None:
        """Write multiple events to the store."""
        ...


def _event_to_dict(event: CollectedEvent) -> dict[str, Any]:
    """Map a CollectedEvent to the dict shape AgentEvent.from_dict() expects.

    AgentEvent.from_dict() looks for:
    - "event_type" or "type" → EventType
    - "timestamp" or "time" → datetime
    - "session_id" → str
    - remaining keys → data payload
    """
    # Spread data first so reserved fields cannot be overridden by payload keys
    payload: dict[str, Any] = dict(event.data)
    payload.update(
        {
            "event_type": event.event_type.value,
            "session_id": event.session_id,
            "timestamp": event.timestamp.isoformat(),
            "event_id": event.event_id,
        }
    )
    return payload


class TimescaleDBObservabilityStore:
    """Observability store backed by TimescaleDB via AgentEventStore + EventBuffer.

    Creates its own EventBuffer instance (not the singleton) to avoid
    coupling to the dashboard's buffer lifecycle.
    """

    #: Waits between attempts while the schema does not exist yet: doubling
    #: from the first, capped at the second.
    SCHEMA_RETRY_SECONDS: tuple[float, float] = (2.0, 30.0)

    def __init__(self, db_url: str) -> None:
        self._db_url = db_url
        self._store: AgentEventStore | None = None
        self._buffer: EventBuffer | None = None
        self._waiting: asyncio.Task[None] | None = None

    async def initialize(self) -> None:
        """Open the store, or start waiting for the API to create its schema.

        THE COLLECTOR NEVER RUNS DDL (#2412). The API is the only owner of the
        observability schema: tables, indexes, the rollup trigger function and
        its backfill. The collector ships on its own release cadence, so a
        collector that also installed schema would install ITS build's trigger
        body over the API's. On 2026-12-03 an older collector did exactly
        that: `reported_observations` stopped being maintained, and every API
        start then found the function "not current" and ran a full rollup
        backfill inside startup. So the store is built with auto-create off,
        whatever SYN_SKIP_AUTO_CREATE_TABLES says, and only validates.

        NEVER BLOCKS STARTUP ON THE SCHEMA. Compose starts the API only once
        the collector is healthy, so a collector that refused to start until
        the schema existed would deadlock a fresh install: the API is what
        creates it. When validation finds the schema missing, this returns,
        the collector serves /health, and a background task re-validates until
        the API has created it. Writes before then raise; on a fresh install
        none can arrive, because no run exists before the API does. Any other
        failure (the database unreachable) still raises, as before.
        """
        if await self._try_open():
            return
        self._waiting = asyncio.create_task(self._open_when_schema_exists())

    async def _try_open(self) -> bool:
        """Open the store and its buffer; False when the schema is not there yet."""
        from syn_adapters.events.buffer import EventBuffer
        from syn_adapters.events.schema import EventStoreSchema, SchemaValidationError
        from syn_adapters.events.store import AgentEventStore

        store = AgentEventStore(self._db_url, schema=EventStoreSchema(skip_auto_create=True))
        try:
            await store.initialize()
        except SchemaValidationError as exc:
            await store.close()
            logger.warning(
                "Observability schema not ready yet (the API creates it; the collector never "
                "does, #2412): %s. Accepting no events until it exists.",
                exc,
            )
            return False
        except BaseException:
            # Any other failure, cancellation included, may leave the pool
            # initialize() opened. Nothing else holds `store`, so close it here.
            await asyncio.shield(store.close())
            raise
        self._store = store
        self._buffer = EventBuffer(store)
        await self._buffer.start()
        logger.info("TimescaleDB observability store initialized")
        return True

    async def _open_when_schema_exists(self) -> None:
        delay, cap = self.SCHEMA_RETRY_SECONDS
        while True:
            await asyncio.sleep(delay)
            try:
                if await self._try_open():
                    return
            except Exception:
                logger.exception("Observability store open failed; retrying")
            delay = min(delay * 2, cap)

    def _ready_buffer(self) -> EventBuffer:
        if self._buffer is None:
            msg = (
                "Observability store not ready: the schema does not exist yet (the API creates "
                "it, #2412), or initialize() was not called"
            )
            raise RuntimeError(msg)
        return self._buffer

    async def write_event(self, event: CollectedEvent) -> None:
        """Write a single event via the buffer."""
        await self._ready_buffer().add(_event_to_dict(event))

    async def write_batch(self, events: list[CollectedEvent]) -> None:
        """Write multiple events via the buffer."""
        await self._ready_buffer().add_many([_event_to_dict(e) for e in events])

    async def close(self) -> None:
        """Stop waiting, flush remaining events and close connections."""
        if self._waiting is not None:
            self._waiting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._waiting
        if self._buffer is not None:
            await self._buffer.stop()
        if self._store is not None:
            await self._store.close()
        logger.info("TimescaleDB observability store closed")


class InMemoryObservabilityStore:
    """In-memory observability store for TESTING ONLY.

    Raises InMemoryStorageError if used outside test/offline environments.
    """

    def __init__(self) -> None:
        from syn_adapters.in_memory import assert_test_only

        assert_test_only()
        self.events: list[dict[str, Any]] = []

    async def write_event(self, event: CollectedEvent) -> None:
        """Store event dict in memory."""
        self.events.append(_event_to_dict(event))

    async def write_batch(self, events: list[CollectedEvent]) -> None:
        """Store multiple event dicts in memory."""
        self.events.extend(_event_to_dict(e) for e in events)

    def clear(self) -> None:
        """Clear all stored events."""
        self.events.clear()
