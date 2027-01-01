"""One line of ``calls.jsonl``. The broker writes none that the proof would not read."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import ESCAPED_BYTES, LONGEST_TEXT

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# Free text that one operation may take: this many inputs of the longest kind, or more short ones.
_MOST_TEXTS = 8
MOST_TEXT_BYTES = _MOST_TEXTS * LONGEST_TEXT * ESCAPED_BYTES
# For all that is no input. ``encoded`` makes it fit, whatever there is.
OTHER_BYTES = 64 * 1024
# Without the line feed. The broker refuses a call with inputs that are longer than their part.
MOST_LINE_BYTES = LONGEST_REQUEST + MOST_TEXT_BYTES + OTHER_BYTES
# For all that a tool says about its result, together.
MOST_TOLD_BYTES = 2048
# In characters.
LONGEST_DETAIL = 2000
_END_OF_DETAIL = 500

# The names of the fields that a line should have, and that did not fit.
LEFT_OUT = "left_out"
# They are short, and without them it is no line of this job.
_ALWAYS = frozenset({"schema", "job", "at", "outcome", "seconds", LEFT_OUT})


def shortened(detail: str) -> str:
    """Cut in the middle: what the operator wrote comes first, and why it failed comes last."""
    if len(detail) <= LONGEST_DETAIL:
        return detail
    mark = f" [cut: it had {len(detail)} characters] "
    start = LONGEST_DETAIL - len(mark) - _END_OF_DETAIL
    return detail[:start] + mark + detail[-_END_OF_DETAIL:]


def encoded(line: JsonObject, told: Mapping[str, JsonValue]) -> tuple[bytes, bool]:
    """Never more than ``MOST_LINE_BYTES``, and whether everything is in it.

    ``told`` is what a tool says about its result. It can be anything that JSON can say. All of it
    is in the line or nothing, because a part could look like the whole.
    """
    if _fits(told):
        whole, left_out = line | {**told}, set[str]()
    else:
        whole, left_out = line | dict.fromkeys(told), {*told}
    raw = _as_bytes(whole, left_out)
    while len(raw) > MOST_LINE_BYTES and (rest := whole.keys() - _ALWAYS):
        # The inputs last: whoever looks what became of a request needs them.
        sizes = {name: (name != "inputs", len(json.dumps(whole[name]))) for name in rest}
        longest = max(sizes, key=lambda name: sizes[name])
        del whole[longest]
        left_out.add(longest)
        raw = _as_bytes(whole, left_out)
    return raw, not left_out


def _as_bytes(line: JsonObject, left_out: set[str]) -> bytes:
    return json.dumps(line | ({LEFT_OUT: [*sorted(left_out)]} if left_out else {})).encode()


def _fits(told: Mapping[str, JsonValue]) -> bool:
    # Nested values can be too deep for whoever reads them.
    if any(isinstance(value, list | dict) for value in told.values()):
        return False
    try:
        return len(json.dumps({**told}, allow_nan=False)) <= MOST_TOLD_BYTES
    except ValueError:
        # 1e400 is infinite for Python, and JSON has no way to write that.
        return False
