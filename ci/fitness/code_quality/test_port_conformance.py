"""Fitness: every port is paired with the thing that implements it (#1305).

``syn_adapters.port_conformance`` is where a port meets its implementation
under an annotation, which is the only place pyright performs the structural
match. A port missing from it is a port nothing checks -- and a Protocol
nothing checks is documentation that can lie: ``WorkflowExecutionRepositoryPort``
disagreed with ``RepositoryAdapter`` over a parameter name through a green
pyright run, because no site anywhere named the port.

pyright enforces that each pairing HOLDS. This enforces that the list is
COMPLETE, which pyright cannot: a port simply left out produces no error.

A port with no implementation in this repository goes in ``_UNIMPLEMENTED``
with its reason. That table is the ratchet -- adding a port is free, adding
one that nothing implements costs an explicit entry.

What counts as a port is deliberately NOT just the ``Port`` name suffix. A
gate keyed on spelling is dodged by a rename, which is the #1188 defect: the
number stays still while the thing it measured walks away. So a ``Protocol``
declared in a ``ports`` package or a ``*_port.py`` module counts too, whatever
it is called -- the location says it is a boundary as loudly as the name does.

Standard: ADR-062 (architectural fitness function standard).
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MANIFEST = _REPO_ROOT / "packages/syn-adapters/src/syn_adapters/port_conformance.py"
_SEARCH_ROOTS = ("packages", "apps")

#: Ports with no implementation in this repository, and why. The reason is the
#: point: each says what would have to exist before a pairing could be written,
#: so the entry stops being true the moment that thing lands.
_UNIMPLEMENTED: dict[str, str] = {
    "DelegateIdentityPort": (
        "By design, the implementation is a harness concern and lands in "
        "agentic-workspace (#895). Contract-tested against a local double in "
        "packages/syn-domain/tests/contexts/agent_sessions/"
        "test_delegate_identity_port.py."
    ),
    "ExecutionStreamProbe": (
        "Implemented by admission when it is wired to the Run Queue (#1310 "
        "item 1.3), which reads the event store. Exercised against a test "
        "double in packages/syn-adapters/tests/test_execution_run_queue_postgres.py."
    ),
    "ForgeReadsPort": (
        "feedback's forge reads (ADR-076-feedback-ticketing). The GitHub adapter "
        "lands with FixResolver in plan PR 12 (#2010); nothing consumes it before then."
    ),
    "IntakeLogPort": (
        "feedback's intake log (ADR-076-feedback-ticketing). The Postgres adapter "
        "lands with Intake in plan PR 3 (#2010); nothing consumes it before then."
    ),
    "RateBucketsPort": (
        "feedback's Intake buckets (ADR-076-feedback-ticketing). The Redis Lua "
        "adapter lands with Intake in plan PR 3 (#2010)."
    ),
    "GitConfigurationPort": (
        "Declared and never implemented or consumed -- no adapter provides it "
        "and no call site asks for it. Kept here rather than deleted because "
        "removing a published port is a separate decision from #1305."
    ),
    "ReplicaBodyEvidencePort": (
        "Reading back a stored transcript row is a store-format concern that "
        "lands with the external APSS exporter/store (#946). Contract-tested in "
        "packages/syn-domain/tests/contexts/agent_sessions/"
        "test_replica_body_evidence_port.py."
    ),
    "RecipeToolsPort": (
        "Implemented in the API (syn_api.services.recipe_tools.RecipeTools, ADR-082), which "
        "the manifest's package may not import. pyright checks the pairing in syn_api._wiring, "
        "where a RecipeTools is handed to a parameter of this port's type."
    ),
    "RemoteTreePort": (
        "The forge adapter lands in PR 6 of "
        "docs/plans/20261015_platform-dispatched-evidence.md (A.15). Until then "
        "it is optional and unwired, so patch presence is recorded unknown. "
        "Exercised against a double in packages/syn-domain/src/syn_domain/"
        "contexts/orchestration/slices/execute_workflow/test_evidence_transport.py."
    ),
}


def _is_protocol(node: ast.ClassDef) -> bool:
    return any("Protocol" in ast.unparse(base) for base in node.bases)


def _is_port_location(path: Path) -> bool:
    """Whether a module's location declares it to be a port boundary.

    Checked alongside the name so that renaming ``FooPort`` to ``FooProtocol``
    does not remove a port from the gate while leaving it in the architecture.
    """
    return "ports" in path.parts or path.stem.endswith("_port")


def _is_production_source(path: Path) -> bool:
    parts = path.parts
    return (
        "src" in parts
        and "tests" not in parts
        and not path.name.startswith("test_")
        and "node_modules" not in parts
    )


def _declared_ports() -> dict[str, Path]:
    """Every ``Protocol`` in production source that is a port by name or location."""
    ports: dict[str, Path] = {}
    for root in _SEARCH_ROOTS:
        for file in sorted((_REPO_ROOT / root).rglob("*.py")):
            if not _is_production_source(file):
                continue
            tree = ast.parse(file.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ClassDef)
                    and _is_protocol(node)
                    and (node.name.endswith("Port") or _is_port_location(file))
                ):
                    ports[node.name] = file.relative_to(_REPO_ROOT)
    return ports


def _manifest_names() -> set[str]:
    """Names the manifest annotates something with.

    Read as the ANNOTATIONS it writes, not as the identifiers it mentions, so
    importing a port and never pairing it does not count as pairing it. Both
    sides of ``import X as Y`` count: the manifest renames two ports that are
    declared twice under one name.
    """
    tree = ast.parse(_MANIFEST.read_text(encoding="utf-8"))
    annotated: set[str] = set()
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.AnnAssign):
            annotated.add(ast.unparse(node.annotation))
        elif isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.asname:
                    aliases[alias.asname] = alias.name
    return {aliases.get(name, name) for name in annotated}


@pytest.mark.architecture
class TestEveryPortIsPaired:
    def test_manifest_is_readable(self) -> None:
        """Guards the checks below: an unreadable manifest would make every
        port look unpaired, or - worse, if the discovery were the thing that
        broke - make every port look paired.
        """
        assert _MANIFEST.is_file(), f"conformance manifest missing at {_MANIFEST}"
        assert _manifest_names(), "manifest annotates nothing"

    def test_discovery_finds_the_port_that_started_this(self) -> None:
        """Pins the discovery itself. Silent under-collection is the failure
        mode that would make this whole test pass over nothing.
        """
        ports = _declared_ports()
        assert "WorkflowExecutionRepositoryPort" in ports
        assert len(ports) > 20, f"suspiciously few ports discovered: {len(ports)}"

    def test_every_port_is_paired_or_declared_unimplemented(self) -> None:
        unpaired = sorted(
            f"{name} ({path})"
            for name, path in _declared_ports().items()
            if name not in _manifest_names() and name not in _UNIMPLEMENTED
        )
        assert not unpaired, (
            "These ports are checked by nothing. Pair each with its "
            f"implementation in {_MANIFEST.relative_to(_REPO_ROOT)}, or add it "
            "to _UNIMPLEMENTED with the reason no implementation exists:\n  "
            + "\n  ".join(unpaired)
        )

    def test_no_stale_unimplemented_entries(self) -> None:
        """An entry that names a port nobody declares any more is permission
        standing open for a name that could come back meaning something else.
        """
        declared = _declared_ports()
        stale = sorted(name for name in _UNIMPLEMENTED if name not in declared)
        assert not stale, (
            "_UNIMPLEMENTED names ports that no longer exist; delete them: " + ", ".join(stale)
        )

    def test_unimplemented_does_not_shadow_a_real_pairing(self) -> None:
        """The two tables must not overlap. A port in both is exempt from the
        pairing check while appearing to satisfy it, so deleting its pairing
        from the manifest would put it back to checked-by-nothing in silence
        -- which is #1305 itself, one level up.
        """
        both = sorted(_manifest_names() & set(_UNIMPLEMENTED))
        assert not both, (
            "These are paired in the manifest, so they are implemented. Drop "
            "their _UNIMPLEMENTED entries; if the note is about one adapter "
            "that does NOT satisfy the port, it belongs in that adapter: " + ", ".join(both)
        )
