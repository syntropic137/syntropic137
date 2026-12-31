"""Which model wrote what a session of Claude Code printed, as far as its report says so.

The report counts what each model wrote. It does not say which of them wrote the final answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.evals.counts import count, is_count
from syn_recipe.runtime.hook_dispatch import as_object

if TYPE_CHECKING:
    from syn_recipe.runtime.hook_dispatch import JsonObject


def is_from(model: str, models: JsonObject, usage: JsonObject) -> bool:
    """Whether ``model`` wrote more than all others together. The same for an arm and a judge.

    Without full counts nobody knows how much a helper did, or whether anything was written at all.
    The counts per model include everything in `usage`, and may include more.
    """
    written = {name: as_object(used).get("outputTokens") for name, used in models.items()}
    if not all(map(is_count, (*written.values(), usage.get("output_tokens")))):
        return False
    total, mine = sum(map(count, written.values())), count(written.get(model))
    return total >= count(usage.get("output_tokens")) and mine > total - mine
