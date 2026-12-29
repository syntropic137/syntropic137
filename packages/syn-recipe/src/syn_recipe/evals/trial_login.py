"""The login that a trial's agent holds, and whether something that the agent left shows it.

The agent can read its login, so it can also print it. Nobody may see what a trial left before it
was searched here. This finds a login that was copied or encoded in a usual way. It cannot find one
that an agent hides on purpose, for example by encrypting it. For that, the account is only for
evals, and the proxy passes no other login on.
"""

from __future__ import annotations

import base64
import re
import traceback
from urllib.parse import unquote_to_bytes

# A part of the login this long counts as the login.
_PART = 16
# Every part of 16 has a piece of 8 that starts at a multiple of 9, so not every place is looked at.
_PIECE = 8
_STEP = _PART - _PIECE + 1
_MOST = 16_384
_BLANKS = b" \t\r\n\v\f"
_HEX = b"0123456789abcdefABCDEF"
_NOT_HEX = bytes(set(range(256)) - set(_HEX))
# As in a list of bytes.
_PREFIXED = re.compile(rb"0[xX]([0-9a-fA-F]{2})")
# How the logins of the providers begin, for one that is not this trial's. The last one also begins
# ordinary Base64, so it needs a beginning of its own and the length of a login.
_PREFIXES = (b"sk-ant-", b"ya29.")
# Its own beginning is checked last, because looking for a fixed text first is much faster.
_JSON_TOKEN = re.compile(rb"eyJ(?<![A-Za-z0-9_+/=-]eyJ)[A-Za-z0-9_-]{16}")


class LeakError(RuntimeError):
    """The login has to be renewed, and nobody may read what the trial left."""


class Login:
    """Never one that can renew itself: the host does that, before a trial.

    An error keeps the variables of the functions it went through, and tools print them. So here
    none of them holds the login or what a trial left once an error leaves.
    """

    def __init__(self, variable: str, token: str) -> None:
        """``variable`` is where the agent's program looks for it."""
        is_name = re.fullmatch(r"[A-Z_]{1,64}", variable) is not None
        is_token = re.fullmatch(rf"[\x21-\x7e]{{{_PART},{_MOST}}}", token) is not None
        self.variable, self.token = variable, token
        del token
        if not is_name:
            msg = "this is not the name of a variable for a login"
            raise ValueError(msg)
        if not is_token:
            msg = f"a login is one word of {_PART} to {_MOST} plain characters"
            raise ValueError(msg)

    def __repr__(self) -> str:
        return f"Login({self.variable})"

    def check(self, **left: bytes) -> None:
        """``left`` is what the trial left, by name. The error only tells the name."""
        try:
            shown = _shown(left, self.token)
        except BaseException as err:
            traceback.clear_frames(err.__traceback__)
            raise
        finally:
            left.clear()
        if shown:
            msg = f"a login is in {' and '.join(shown)} of the trial: renew the login"
            raise LeakError(msg)


def _shown(left: dict[str, bytes], token: str) -> list[str]:
    forms = _forms(token.encode())
    parts = {form[i : i + _PART] for form in forms for i in range(len(form) - _PART + 1)}
    return [name for name, text in left.items() if _shows(text, parts)]


def _forms(raw: bytes) -> set[bytes]:
    return {raw, raw.hex().encode(), *_in_base64(raw)}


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
    if _is_others(text) or _is_others(plain):
        return True
    # Tools for bytes print them in groups, and others break long lines.
    joined = text.translate(None, _BLANKS)
    # Each on its own, because leaving out blanks can make an escape that was not there.
    forms = {text, plain, joined, unquote_to_bytes(joined), plain.translate(None, _BLANKS)}
    # Whatever is between the digits. What is left of ordinary text is never the login by chance.
    # Both ways, because "0x" can also be a last digit and what comes after it.
    unprefixed = _PREFIXED.sub(rb"\1", text)
    forms |= {form.translate(None, _NOT_HEX).lower() for form in (text, unprefixed)}
    return any(_has_part(form, parts) for form in forms)


def _is_others(text: bytes) -> bool:
    return any(prefix in text for prefix in _PREFIXES) or _JSON_TOKEN.search(text) is not None


def _has_part(text: bytes, parts: set[bytes]) -> bool:
    pieces = {part[i : i + _PIECE] for part in parts for i in range(_STEP)}
    return any(
        text[start : start + _PART] in parts
        for i in range(0, len(text), _STEP)
        if text[i : i + _PIECE] in pieces
        for start in range(max(0, i - _STEP + 1), i + 1)
    )
