"""How long a line of ``calls.jsonl`` can be. The broker keeps to it, and the proof relies on it."""

from __future__ import annotations

from syn_recipe.evals.sockets import LONGEST_REQUEST
from syn_recipe.http_inputs import ESCAPED_BYTES, LONGEST_TEXT
from syn_recipe.jobs.files import Limits

# Free text that one operation may take: this many inputs of the longest kind, or more short ones.
_MOST_TEXTS = 8
MOST_TEXT_BYTES = _MOST_TEXTS * LONGEST_TEXT * ESCAPED_BYTES
# Of the contract, as ``id@version``.
LONGEST_CONTRACT = 200
# In characters. What an operator wrote about an exit code or a status can be longer, and is cut.
LONGEST_DETAIL = 2000
# One returned file: a name of 64 characters, a digest, a type and a size.
_FILE_BYTES = 256
# All that is left: the keys, the names of the tool and the operation, ids, times and numbers.
_REST_BYTES = 4096

MOST_LINE_BYTES = (
    # The inputs: first all but free text, with every name.
    LONGEST_REQUEST
    + MOST_TEXT_BYTES
    + LONGEST_DETAIL * ESCAPED_BYTES
    + Limits().files * _FILE_BYTES
    + _REST_BYTES
)
