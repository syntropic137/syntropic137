"""Fitness function: the collector owns no observability schema (#2412).

The API is the only process that installs observability DDL: tables, indexes,
the usage-rollup trigger function and its backfill. The collector ships on its
own cadence, so any DDL path in it installs an OLDER build's schema over the
API's. On 2026-12-03 an older collector reinstalled its trigger body:
`reported_observations` stopped being maintained, and every API start ran a
full rollup backfill inside startup.

Measured by AST over every module in `packages/syn-collector/src`:
  - no string, f-string included, carries a DDL statement: `CREATE`,
    `ALTER` or `DROP` in any case, followed by a schema object word (`table`,
    `index`, `trigger`, `function`, ...) or by an f-string hole
    (`f"create {kind} ..."`). Prose ("drop nothing here") has no object word
    and passes;
  - nothing calls `ensure_schema` or any other schema step: every
    `_create_*` method plus `ensure_schema` and `backfill_usage_rollup`, read
    from `EventStoreSchema` so a new step is covered the day it is added;
  - every `EventStoreSchema(...)` passes `skip_auto_create=True` as a literal;
  - every `AgentEventStore(...)` passes `schema=EventStoreSchema(skip_auto_create=True)`
    as a call, not a variable or `None`: anything else reads
    SYN_SKIP_AUTO_CREATE_TABLES and owns the DDL whenever that is unset.
Both constructors are matched under any name they are imported or assigned
as (`import ... as X`, `X = AgentEventStore`).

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

#: Any case: SQL is not always uppercase. The object word (or an f-string
#: hole standing in for one) is what separates a statement from prose.
_DDL = re.compile(
    r"\b(create|alter|drop)\s+(or\s+replace\s+)?(unique\s+)?(materialized\s+)?"
    r"(table|index|trigger|function|procedure|extension|view|schema|type|sequence|"
    r"policy|role|database|rule|aggregate|domain|\{\})",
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

_CONSTRUCTORS = ("AgentEventStore", "EventStoreSchema")


def _modules() -> list[Path]:
    return sorted((repo_root() / _COLLECTOR_SRC).rglob("*.py"))


def _aliases(tree: ast.AST) -> dict[str, str]:
    """Every local name bound to one of the constructors, mapped to which one."""
    names = {c: c for c in _CONSTRUCTORS}
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            bound: list[tuple[str, str]] = []
            if isinstance(node, ast.ImportFrom):
                bound = [(a.asname or a.name, a.name) for a in node.names]
            elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Name | ast.Attribute):
                src = node.value.id if isinstance(node.value, ast.Name) else node.value.attr
                bound = [(t.id, src) for t in node.targets if isinstance(t, ast.Name)]
            for local, src in bound:
                if src in names and local not in names:
                    names[local] = names[src]
                    changed = True
    return names


def _callee(call: ast.Call, aliases: dict[str, str]) -> str | None:
    if isinstance(call.func, ast.Attribute):
        return aliases.get(call.func.attr, call.func.attr)
    if isinstance(call.func, ast.Name):
        return aliases.get(call.func.id, call.func.id)
    return None


def _is_non_owning_schema(node: ast.expr | None, aliases: dict[str, str]) -> bool:
    if not (isinstance(node, ast.Call) and _callee(node, aliases) == "EventStoreSchema"):
        return False
    skip = {k.arg: k.value for k in node.keywords if k.arg}.get("skip_auto_create")
    return isinstance(skip, ast.Constant) and skip.value is True


def _text(node: ast.AST) -> str | None:
    """A string literal's text; an f-string's literal parts with `{}` for each hole."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}"
            for v in node.values
        )
    return None


def _violations(path: Path, root: Path | None = None) -> list[str]:
    tree = ast.parse(path.read_text(), filename=str(path))
    rel = path.relative_to(root or repo_root())
    aliases = _aliases(tree)
    found: list[str] = []
    # An f-string's literal parts are read once, through the f-string.
    in_fstring = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for node in ast.walk(tree):
        text = None if id(node) in in_fstring else _text(node)
        if text is not None and _DDL.search(text):
            found.append(f"{rel}:{getattr(node, 'lineno', '?')}: DDL keyword in a string")
        if not isinstance(node, ast.Call):
            continue
        name = _callee(node, aliases)
        if name in _SCHEMA_STEPS:
            found.append(f"{rel}:{node.lineno}: calls schema step `{name}`")
        if name == "EventStoreSchema" and not _is_non_owning_schema(node, aliases):
            found.append(
                f"{rel}:{node.lineno}: EventStoreSchema(...) without skip_auto_create=True"
            )
        if name == "AgentEventStore":
            schema = {k.arg: k.value for k in node.keywords if k.arg}.get("schema")
            if not _is_non_owning_schema(schema, aliases):
                found.append(
                    f"{rel}:{node.lineno}: AgentEventStore(...) without "
                    "schema=EventStoreSchema(skip_auto_create=True) "
                    "(otherwise it owns the DDL whenever SYN_SKIP_AUTO_CREATE_TABLES is unset)"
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
        """Each rule fails on the shape it exists for, renamed or not (non-vacuous)."""
        bad = tmp_path / "bad.py"
        bad.write_text(
            "from x import AgentEventStore, EventStoreSchema\n"
            "from x import AgentEventStore as Store\n"
            "Schema = EventStoreSchema\n"
            "SQL = 'CREATE OR REPLACE FUNCTION f() RETURNS trigger'\n"
            "kind = 'TABLE'\n"
            "built = f'CREATE {kind} agent_events (time timestamptz)'\n"
            "lower = 'create table leaked (id int)'\n"
            "lower_f = f'drop {kind} leaked'\n"
            "s = EventStoreSchema()\n"
            "t = Schema(skip_auto_create=flag)\n"
            "a = AgentEventStore(url)\n"
            "b = Store(url)\n"
            "c = AgentEventStore(url, schema=None)\n"
            "d = AgentEventStore(url, schema=s)\n"
            "async def go(conn):\n"
            "    await s.ensure_schema(conn)\n"
            "    await s._create_usage_rollup(conn)\n"
        )
        found = "\n".join(_violations(bad, root=tmp_path))
        assert found.count("DDL keyword in a string") == 4
        assert found.count("without skip_auto_create=True") == 2
        assert found.count("AgentEventStore(...) without") == 4
        assert "`ensure_schema`" in found and "`_create_usage_rollup`" in found

    def test_the_compliant_shape_passes(self, tmp_path: Path) -> None:
        good = tmp_path / "good.py"
        good.write_text(
            "from x import AgentEventStore as Store, EventStoreSchema as S\n"
            "store = Store(url, schema=S(skip_auto_create=True))\n"
            "note = 'the API creates the schema; drop nothing here'\n"
            "log = 'Create a session, then alter its owner'\n"
        )
        assert _violations(good, root=tmp_path) == []

    def test_the_step_list_is_read_from_the_schema(self) -> None:
        assert {"ensure_schema", "backfill_usage_rollup", "_create_usage_rollup"} <= _SCHEMA_STEPS
