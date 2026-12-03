"""The collector never installs observability schema; the API owns it (#2412).

On 2026-12-03 an older collector image reinstalled its own build's usage-rollup
trigger body over the API's. `reported_observations` stopped being maintained,
and every API start ran a full rollup backfill inside startup.
"""

from __future__ import annotations

import pytest

from syn_adapters.events import buffer as buffer_module
from syn_adapters.events import store as store_module
from syn_adapters.events.schema import EventStoreSchema
from syn_collector.collector.store import TimescaleDBObservabilityStore

pytestmark = pytest.mark.unit


class _RecordingConn:
    """Records every statement; answers validation as if the schema exists."""

    def __init__(self) -> None:
        self.executed: list[str] = []

    async def execute(self, sql: str, *args: object) -> str:
        self.executed.append(sql)
        return ""


@pytest.mark.parametrize("env_value", ["", "false", "FALSE"])
async def test_the_collector_store_never_auto_creates_schema(
    monkeypatch: pytest.MonkeyPatch, env_value: str
) -> None:
    """Whatever SYN_SKIP_AUTO_CREATE_TABLES says, the collector builds a non-owning store."""
    monkeypatch.setenv("SYN_SKIP_AUTO_CREATE_TABLES", env_value)
    built: list[EventStoreSchema] = []

    class _Store:
        def __init__(self, conn_string: str, schema: EventStoreSchema | None = None) -> None:
            assert schema is not None, "the collector must pass its own schema policy"
            built.append(schema)

        async def initialize(self) -> None:
            return None

    class _Buffer:
        def __init__(self, store: object) -> None:
            pass

        async def start(self) -> None:
            return None

    monkeypatch.setattr(store_module, "AgentEventStore", _Store)
    monkeypatch.setattr(buffer_module, "EventBuffer", _Buffer)

    await TimescaleDBObservabilityStore("postgresql://unused").initialize()

    assert [s.skip_auto_create for s in built] == [True]


async def test_a_non_owning_schema_runs_no_ddl_at_all(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not even CREATE EXTENSION: only validation reads, never a statement."""
    validated: list[bool] = []

    async def _validate(self: EventStoreSchema, conn: object) -> None:
        validated.append(True)

    monkeypatch.setattr(EventStoreSchema, "validate", _validate)
    conn = _RecordingConn()

    await EventStoreSchema(skip_auto_create=True).ensure_schema(conn)  # type: ignore[arg-type]  # a recording double, not asyncpg

    assert conn.executed == []
    assert validated == [True]


async def test_an_owning_schema_still_creates_the_extension(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The API's path is unchanged: the owner creates the extension first."""
    calls: list[str] = []

    async def _record(self: EventStoreSchema, conn: object) -> None:
        calls.append("ddl")

    for name in (
        "_create_table",
        "_create_indexes",
        "_configure_compression",
        "_create_day_rollup",
        "_create_rollup_execution_index",
        "_create_usage_rollup",
        "validate",
    ):
        monkeypatch.setattr(EventStoreSchema, name, _record)

    class _NoLock:
        async def __aenter__(self) -> None:
            return None

        async def __aexit__(self, *exc: object) -> None:
            return None

    from syn_adapters.events import schema as schema_module

    monkeypatch.setattr(schema_module, "_day_rollup_startup_lock", lambda _conn: _NoLock())
    conn = _RecordingConn()

    await EventStoreSchema(skip_auto_create=False).ensure_schema(conn)  # type: ignore[arg-type]  # a recording double, not asyncpg

    assert conn.executed and "CREATE EXTENSION" in conn.executed[0]
