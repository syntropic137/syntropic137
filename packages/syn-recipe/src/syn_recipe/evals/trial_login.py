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
from urllib.parse import quote, unquote_to_bytes

# A part of the login this long counts as the login.
_PART = 16
# Every part of 16 has a piece of 8 that starts at a multiple of 9, so not every place is looked at.
_PIECE = 8
_STEP = _PART - _PIECE + 1
_MOST = 16_384
_BLANKS = b" \t\r\n\v\f"
# What tools leave as it is in an address: nothing, a path, or a whole address.
_UNESCAPED = ("", "/", ";/?:@&=+$,#")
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
        if not re.fullmatch(r"[A-Z_]{1,64}", self.variable):
            msg = "this is not the name of a variable for a login"
            raise ValueError(msg)
        if not re.fullmatch(rf"[\x21-\x7e]{{{_PART},{_MOST}}}", self.token):
            msg = f"a login is one word of {_PART} to {_MOST} plain characters"
            raise ValueError(msg)

    def check(self, **left: bytes) -> None:
        """``left`` is what the trial left, by name. The error only tells the name."""
        shown = _shown(left, self.token)
        # An error keeps this function's variables, and tools print them. ``self`` hides its token.
        left.clear()
        if shown:
            msg = f"a login is in {' and '.join(shown)} of the trial: renew the login"
            raise LeakError(msg)


def _shown(left: dict[str, bytes], token: str) -> list[str]:
    forms = _forms(token.encode())
    parts = {form[i : i + _PART] for form in forms for i in range(len(form) - _PART + 1)}
    return [name for name, text in left.items() if _shows(text, parts)]


def _forms(raw: bytes) -> set[bytes]:
    digits, escaped = raw.hex(), "".join(f"%{byte:02x}" for byte in raw)
    texts = [form for text in (digits, escaped) for form in (text, text.upper())]
    texts += [quote(raw, safe=kept) for kept in _UNESCAPED]
    return {raw, *(text.encode() for text in texts), *_in_base64(raw)}


def _in_base64(raw: bytes) -> set[bytes]:
    """It looks different depending on how many bytes are before it."""
    found: set[bytes] = set()
    for before in range(3):
        # The first characters also depend on what is before it.
        first = -(-before * 8 // 6)
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            found.add(encode(bytes(before) + raw)[first:])
    return found


def _shows(text: bytes, parts: set[bytes]) -> bool:
    # Which characters are escaped in an address depends on the tool, so this undoes them all.
    plain = unquote_to_bytes(text)
    # Not without blanks, where "they Just" has one too.
    if any(prefix in form for prefix in _PREFIXES for form in (text, plain)):
        return True
    # Tools for bytes print them in groups, and others break long lines.
    joined = text.translate(None, _BLANKS)
    # Each on its own, because leaving out blanks can make an escape that was not there.
    forms = {text, plain, joined, unquote_to_bytes(joined), plain.translate(None, _BLANKS)}
    return any(_has_part(form, parts) for form in forms)


def _has_part(text: bytes, parts: set[bytes]) -> bool:
    pieces = {part[i : i + _PIECE] for part in parts for i in range(_STEP)}
    return any(
        text[start : start + _PART] in parts
        for i in range(0, len(text), _STEP)
        if text[i : i + _PIECE] in pieces
        for start in range(max(0, i - _STEP + 1), i + 1)
    )
