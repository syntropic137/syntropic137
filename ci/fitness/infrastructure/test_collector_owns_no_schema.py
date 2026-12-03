"""Fitness function: the collector owns no observability schema (#2412).

The API is the only process that installs observability DDL: tables, indexes,
the usage-rollup trigger function and its backfill. The collector ships on its
own cadence, so any DDL path in it installs an OLDER build's schema over the
API's. On 2026-12-03 an older collector reinstalled its trigger body:
`reported_observations` stopped being maintained, and every API start ran a
full rollup backfill inside startup.

Measured by AST over every module in `packages/syn-collector/src`:
  - no string literal carries a DDL statement;
  - nothing calls `ensure_schema` or any other schema step: every public
    and `_create_*` method `EventStoreSchema` defines, read from the class so
    a new step is covered the day it is added;
  - every `EventStoreSchema(...)` passes `skip_auto_create=True` as a literal;
  - every `AgentEventStore(...)` passes `schema=` (else it would read
    SYN_SKIP_AUTO_CREATE_TABLES and own the DDL whenever that is unset).

Principle: 8. Explicit infrastructure contracts (docs/architecture/architectural-fitness.md)
"""

from __future__ import annotations

import ast
import re
from typing import TYPE_CHECKING

import pytest
from ci.fitness.conftest import repo_root

from syn_adapters.events.schema import EventStoreSchema

if TYPE_CHECKING:
    from pathlib import Path

_COLLECTOR_SRC = "packages/syn-collector/src"

_DDL = re.compile(
    r"\b(CREATE|ALTER|DROP)\s+(OR\s+REPLACE\s+)?"
    r"(TABLE|INDEX|UNIQUE\s+INDEX|TRIGGER|FUNCTION|EXTENSION|VIEW|MATERIALIZED\s+VIEW|SCHEMA|TYPE)\b",
    re.IGNORECASE,
)
#: The schema's own steps, named by the class rather than by a pattern: a
#: pattern also matched the watcher's unrelated `_create_watch_task`.
_SCHEMA_STEPS = frozenset(
    name
    for name in vars(EventStoreSchema)
    if callable(getattr(EventStoreSchema, name))
    and (name.startswith("_create_") or name in {"ensure_schema", "backfill_usage_rollup"})
)


def _modules() -> list[Path]:
    root = repo_root() / _COLLECTOR_SRC
    return sorted(root.rglob("*.py"))


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    if isinstance(call.func, ast.Name):
        return call.func.id
    return None


def _violations(path: Path, root: Path | None = None) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    rel = path.relative_to(root or repo_root())
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _DDL.search(node.value)
        ):
            found.append(f"{rel}:{node.lineno}: DDL in a string literal")
        if not isinstance(node, ast.Call):
            continue
        name = _called_name(node)
        if name is None:
            continue
        if name in _SCHEMA_STEPS:
            found.append(f"{rel}:{node.lineno}: calls schema step `{name}`")
        kwargs = {k.arg: k.value for k in node.keywords if k.arg}
        if name == "EventStoreSchema":
            skip = kwargs.get("skip_auto_create")
            if not (isinstance(skip, ast.Constant) and skip.value is True):
                found.append(
                    f"{rel}:{node.lineno}: EventStoreSchema(...) without skip_auto_create=True"
                )
        if name == "AgentEventStore" and "schema" not in kwargs:
            found.append(
                f"{rel}:{node.lineno}: AgentEventStore(...) without schema= "
                "(would own the DDL whenever SYN_SKIP_AUTO_CREATE_TABLES is unset)"
            )
    return found


@pytest.mark.architecture
class TestCollectorOwnsNoSchema:
    def test_the_scan_sees_the_collector(self) -> None:
        """A scan over nothing would pass for the wrong reason."""
        names = {p.name for p in _modules()}
        assert "store.py" in names, f"no collector modules found under {_COLLECTOR_SRC}"

    def test_no_collector_module_has_a_ddl_path(self) -> None:
        violations = [v for p in _modules() for v in _violations(p)]
        assert not violations, (
            "The collector must never install or replace observability schema; the API "
            "owns it (#2412). Build the store with "
            "`AgentEventStore(url, schema=EventStoreSchema(skip_auto_create=True))` and move "
            "any DDL to syn_adapters.events.schema, which only the API runs:\n  "
            + "\n  ".join(violations)
        )

    def test_the_check_catches_each_shape(self, tmp_path: Path) -> None:
        """Each rule fails on the shape it exists for (non-vacuous)."""
        bad = tmp_path / "bad.py"
        bad.write_text(
            "from x import AgentEventStore, EventStoreSchema\n"
            "SQL = 'CREATE OR REPLACE FUNCTION f() RETURNS trigger'\n"
            "s = EventStoreSchema()\n"
            "t = EventStoreSchema(skip_auto_create=flag)\n"
            "a = AgentEventStore(url)\n"
            "async def go(conn):\n"
            "    await s.ensure_schema(conn)\n"
            "    await s._create_usage_rollup(conn)\n"
        )
        found = _violations(bad, root=tmp_path)
        kinds = "\n".join(found)
        assert "DDL in a string literal" in kinds
        assert kinds.count("without skip_auto_create=True") == 2
        assert "AgentEventStore(...) without schema=" in kinds
        assert "`ensure_schema`" in kinds and "`_create_usage_rollup`" in kinds

    def test_the_step_list_is_read_from_the_schema(self) -> None:
        assert {"ensure_schema", "backfill_usage_rollup", "_create_usage_rollup"} <= _SCHEMA_STEPS
