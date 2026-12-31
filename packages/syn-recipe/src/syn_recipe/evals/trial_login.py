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

# A part of the login this long counts as the login.
_PART = 16
# Every part of 16 has a piece of 8 that starts at a multiple of 9, so not every place is looked at.
_PIECE = 8
_STEP = _PART - _PIECE + 1
_MOST = 16_384
_BLANKS = b" \t\r\n\v\f"
_HEX = b"0123456789abcdefABCDEF"
_NOT_HEX = bytes(set(range(256)) - set(_HEX))
_ESCAPED = re.compile(rb"%([2-7][0-9a-fA-F])")
_PLAIN = bytes(range(0x21, 0x7F))
# As in a list of bytes, which may be cut off in the middle of one.
_PREFIXED = re.compile(rb"0[xX]([0-9a-fA-F]{1,2})")
# What xxd, hexdump and od write before each line, and whatever a log or an indent put before that.
_OFFSETS = re.compile(rb"^.*?(?<![0-9a-fA-F])[0-9a-fA-F]{6,16}:?[ \t]+", re.MULTILINE)
# The text that xxd and "hexdump -C" write after it. The second also has two blanks in the middle.
_TEXT_COLUMNS = (re.compile(rb"  .*$", re.MULTILINE), re.compile(rb"  \|.*$", re.MULTILINE))
# How the logins of the providers begin, for one that is not this trial's. The last one also begins
# ordinary Base64, so it needs a beginning of its own and the length of a login.
_PREFIXES = (b"sk-ant-", b"ya29.")
# Its own beginning is checked last, because looking for a fixed text first is much faster.
_JSON_TOKEN = re.compile(rb"eyJ(?<![A-Za-z0-9_+/-]eyJ)[A-Za-z0-9_-]{16}")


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
        # Without "%", because nobody could tell what is an escape in it. No provider uses it.
        is_token = re.fullmatch(rf"[\x21-\x24\x26-\x7e]{{{_PART},{_MOST}}}", token) is not None
        self.variable, self.token = variable, token
        del token
        if not is_name:
            msg = "this is not the name of a variable for a login"
            raise ValueError(msg)
        if not is_token:
            msg = f"a login is one word of {_PART} to {_MOST} plain characters, without %"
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
    return [n for n, text in left.items() if _is_others(text) or _shows(text, parts, token)]


def _forms(raw: bytes) -> set[bytes]:
    # hexdump writes the two bytes of each pair the other way round.
    pairs = (raw[start : start + (len(raw) - start) // 2 * 2] for start in range(2))
    swapped = {b"".join(p[i : i + 2][::-1] for i in range(0, len(p), 2)) for p in pairs}
    return {raw, *(form.hex().encode() for form in (raw, *swapped)), *_in_base64(raw)}


def _in_base64(raw: bytes) -> set[bytes]:
    """It looks different depending on how many bytes are before it."""
    found: set[bytes] = set()
    for before in range(3):
        # The first characters also depend on what is before it.
        first = -(-before * 8 // 6)
        for encode in (base64.b64encode, base64.urlsafe_b64encode):
            found.add(encode(bytes(before) + raw)[first:])
    return found


def _shows(text: bytes, parts: set[bytes], token: str) -> bool:
    # Tools for bytes print them in groups, and others break long lines.
    joined = text.translate(None, _BLANKS)
    # Whatever is between the digits. What is left of ordinary text is never the login by chance.
    # Both ways, because "0x" can also be a last digit and what comes after it.
    listed = (_PREFIXED.sub(rb"\1", form) for form in (text, joined))
    lines = _OFFSETS.sub(b"", text)
    dumped = (text, *listed, lines, *(column.sub(b"", lines) for column in _TEXT_COLUMNS))
    forms = {form.translate(None, _NOT_HEX).lower() for form in dumped}
    # As od writes characters.
    forms.add(lines.translate(None, _BLANKS))
    # Which characters are escaped in an address depends on the tool. Only those of the login are
    # undone, or a "%" before it would take its first ones. Most tools leave letters and digits.
    signs = "".join(c for c in token if not c.isalnum())
    # Each on its own, because leaving out blanks can make an escape that was not there.
    for form in (text, joined):
        plain = [_unescaped(form, wanted.encode()) for wanted in (token, signs)]
        forms |= {form, *plain, *(each.translate(None, _BLANKS) for each in plain)}
    return any(_has_part(form, parts) for form in forms)


def _unescaped(text: bytes, wanted: bytes) -> bytes:
    def undo(found: re.Match[bytes]) -> bytes:
        character = bytes.fromhex(found[1].decode())
        return character if character in wanted else found[0]

    return _ESCAPED.sub(undo, text)


def _is_others(text: bytes) -> bool:
    return any(
        any(prefix in form for prefix in _PREFIXES) or _JSON_TOKEN.search(form)
        for form in (text, _unescaped(text, _PLAIN))
    )


def _has_part(text: bytes, parts: set[bytes]) -> bool:
    pieces = {part[i : i + _PIECE] for part in parts for i in range(_STEP)}
    return any(
        text[start : start + _PART] in parts
        for i in range(0, len(text), _STEP)
        if text[i : i + _PIECE] in pieces
        for start in range(max(0, i - _STEP + 1), i + 1)
    )
