"""Which test of a run comes first."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pytest


def _is_the_codex_probe(item: pytest.Item) -> bool:
    is_integration = item.get_closest_marker("integration") is not None
    return is_integration and item.path.name == "test_codex_probe.py"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """The live Codex probe runs before every other integration test.

    CI stops at the first failure, and this probe is the only place where the real Codex runs. A
    failure somewhere else must not cost its result.
    """
    items.sort(key=lambda item: not _is_the_codex_probe(item))
