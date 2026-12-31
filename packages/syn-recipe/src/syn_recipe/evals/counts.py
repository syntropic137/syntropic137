"""Counts that a vendor's program reports. They can be anything that JSON can hold."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from syn_recipe.runtime.hook_dispatch import JsonValue


def is_count(value: JsonValue) -> bool:
    # A bool is an int too.
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def count(value: JsonValue) -> int:
    return value if is_count(value) and isinstance(value, int) else 0
