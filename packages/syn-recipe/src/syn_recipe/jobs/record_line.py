"""One line of ``calls.jsonl``. The broker writes none that the proof would not read."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import ESCAPED_BYTES, LONGEST_TEXT

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# Free text that one operation may take: this many inputs of the longest kind, or more short ones.
_MOST_TEXTS = 8
MOST_TEXT_BYTES = _MOST_TEXTS * LONGEST_TEXT * ESCAPED_BYTES
# For all that is no input. It needs about half of this at most.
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


def within_budget(told: Mapping[str, JsonValue]) -> bool:
    """Whether what a tool says about its result can be recorded. It can be anything that JSON can
    say, and all of it is on record or nothing, because a part could look like the whole."""
    # Nested values can be too deep for whoever reads them.
    if any(isinstance(value, list | dict) for value in told.values()):
        return False
    try:
        return len(json.dumps({**told}, allow_nan=False)) <= MOST_TOLD_BYTES
    except ValueError:
        # 1e400 is infinite for Python, and JSON has no way to write that.
        return False


def encoded(line: JsonObject, left_out: Iterable[str]) -> bytes:
    """Never more than ``MOST_LINE_BYTES``. ``left_out`` is what the caller had to leave out.

    The loop is only a last guard. Every field has a limit before anything is sent or run: inputs,
    contract, detail, files and what a tool says, and names and ids are short. So nothing known
    makes a line too long. If something does one day, the longest field goes and is named, the
    inputs last, because whoever looks what became of a request needs them.
    """
    whole, gone = dict(line), {*left_out}
    while True:
        raw = json.dumps(whole | ({LEFT_OUT: [*sorted(gone)]} if gone else {})).encode()
        rest = whole.keys() - _ALWAYS
        if len(raw) <= MOST_LINE_BYTES or not rest:
            return raw
        longest = max(rest, key=lambda name: (name != "inputs", len(json.dumps(whole[name]))))
        del whole[longest]
        gone.add(longest)
