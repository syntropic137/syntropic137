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
    The counts per model include everything in `usage`, and may include more. It need not be there.
    """
    written = {name: as_object(used).get("outputTokens") for name, used in models.items()}
    if not all(map(is_count, (*written.values(), usage.get("output_tokens", 0)))):
        return False
    total, mine = sum(map(count, written.values())), count(written.get(model))
    return total >= count(usage.get("output_tokens")) and mine > total - mine


def written(models: JsonObject, usage: JsonObject) -> int:
    """The tokens of all models together. The report can leave out the total."""
    if "output_tokens" in usage:
        return count(usage["output_tokens"])
    return sum(count(as_object(used).get("outputTokens")) for used in models.values())


def has_output(report: JsonObject) -> bool:
    """Any sign of an answer: a text, or a count of tokens that is not there or is not zero."""
    models, usage = as_object(report.get("modelUsage")), as_object(report.get("usage"))
    written = [as_object(used).get("outputTokens") for used in models.values()]
    counts = (*written, usage.get("output_tokens", 0))
    return bool(report.get("result")) or any(not is_count(n) or count(n) for n in counts)
