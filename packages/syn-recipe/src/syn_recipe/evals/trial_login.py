"""The login that a trial's agent holds, and whether something that the agent left shows it.

The agent can read its login, so it can also print it. Nobody may see what a trial left before it
was searched here. This finds a login that was copied or encoded in a usual way. It cannot find one
that an agent hides on purpose, for example by encrypting it. For that, the account is only for
evals, and the proxy passes no other login on.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass, field
from urllib.parse import quote

# A part of the login this long counts as the login.
_PART = 16
# Every part of 16 has a piece of 8 that starts at a multiple of 9, so not every place is looked at.
_PIECE = 8
_STEP = _PART - _PIECE + 1
_MOST = 16_384
_BLANKS = b" \t\r\n\v\f"
# How the logins of the providers begin, for one that is not this trial's.
_PREFIXES = (b"sk-ant-", b"ya29.", b"eyJ")


class LeakError(RuntimeError):
    """The login has to be renewed, and nobody may read what the trial left."""


@dataclass(frozen=True)
class Login:
    """Never one that can renew itself: the host does that, before a trial."""

    # Where the agent's program looks for it.
    variable: str
    token: str = field(repr=False)

    def __post_init__(self) -> None:
        if not re.fullmatch(rf"[\x21-\x7e]{{{_PART},{_MOST}}}", self.token):
            msg = f"a login is one word of {_PART} to {_MOST} plain characters"
            raise ValueError(msg)

    def check(self, **left: bytes) -> None:
        """``left`` is what the trial left, by name. The error only tells the name."""
        parts = {form[i : i + _PART] for form in _forms(self.token) for i in _starts(form)}
        shown = [name for name, text in left.items() if _shows(text, parts)]
        # Its caller would keep it for as long as somebody has the error.
        left.clear()
        if shown:
            msg = f"a login is in {' and '.join(shown)} of the trial: renew the login"
            raise LeakError(msg)


def _starts(form: bytes) -> range:
    return range(len(form) - _PART + 1)


def _forms(token: str) -> set[bytes]:
    raw = token.encode()
    digits = raw.hex()
    escaped = "".join(f"%{byte:02x}" for byte in raw)
    texts = (digits, digits.upper(), escaped, escaped.upper(), quote(token, safe=""))
    return {raw, *(text.encode() for text in texts), *_in_base64(raw)}


def _in_base64(raw: bytes) -> set[bytes]:
    """It looks different depending on how many bytes are before it."""
    found: set[bytes] = set()
    for before in range(3):
        padded = bytes(before) + raw
        # Without the characters that also depend on what is around it.
        whole = padded[: len(padded) // 3 * 3]
        first = -(-before * 8 // 6)
        found |= {encode(whole)[first:] for encode in (base64.b64encode, base64.urlsafe_b64encode)}
    return found


def _shows(text: bytes, parts: set[bytes]) -> bool:
    if any(prefix in text for prefix in _PREFIXES):
        return True
    # Tools for bytes print them in groups, and others break long lines.
    return _has_part(text, parts) or _has_part(text.translate(None, _BLANKS), parts)


def _has_part(text: bytes, parts: set[bytes]) -> bool:
    pieces = {part[i : i + _PIECE] for part in parts for i in range(_STEP)}
    return any(
        text[start : start + _PART] in parts
        for i in range(0, len(text), _STEP)
        if text[i : i + _PIECE] in pieces
        for start in range(max(0, i - _STEP + 1), i + 1)
    )
