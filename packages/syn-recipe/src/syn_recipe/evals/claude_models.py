"""Which model wrote what a session of Claude Code printed, as far as its report says so.

The report counts what each model wrote. It does not say which of them wrote the final answer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.evals.counts import count, is_count
from syn_recipe.runtime.hook_dispatch import as_object

if TYPE_CHECKING:
    from syn_recipe.runtime.hook_dispatch import JsonObject


def _wrote_alone(used: JsonObject, usage: JsonObject) -> bool:
    """Nobody else to credit, so it may leave the count out. A wrong one is still wrong."""
    total = usage.get("output_tokens", 0)
    if not is_count(total):
        return False
    if "outputTokens" not in used:
        return bool(used)
    return is_count(used["outputTokens"]) and count(used["outputTokens"]) >= count(total)


def _wrote_most(model: str, models: JsonObject, usage: JsonObject) -> bool:
    """Without full counts nobody knows how much a helper did.

    The counts per model include everything in `usage`, and may include more.
    """
    written = {name: as_object(used).get("outputTokens") for name, used in models.items()}
    if not all(map(is_count, (*written.values(), usage.get("output_tokens")))):
        return False
    total, mine = sum(map(count, written.values())), count(written.get(model))
    return total >= count(usage.get("output_tokens")) and mine > total - mine


def is_from(model: str, models: JsonObject, usage: JsonObject) -> bool:
    """Whether ``model`` wrote more than all others together. The same for an arm and a judge."""
    if model not in models:
        return False
    if len(models) == 1:
        return _wrote_alone(as_object(models[model]), usage)
    return _wrote_most(model, models, usage)
