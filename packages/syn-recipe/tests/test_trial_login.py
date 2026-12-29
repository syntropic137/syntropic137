"""A login in what a trial left is found, however it was usually written. None here is real."""

from __future__ import annotations

import base64
import random
import string
import time
import traceback
from typing import TYPE_CHECKING
from urllib.parse import quote

import pytest

from syn_recipe.evals import trial_login
from syn_recipe.evals.trial_login import LeakError, Login

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

# Without a known beginning, so that only the login itself can be what is found.
_LETTERS = string.ascii_letters + string.digits + "-_+/=."
TOKEN = "".join(random.Random(137).choices(_LETTERS, k=108))
LOGIN = Login("LOGIN", TOKEN)


def _grouped(raw: bytes) -> bytes:
    """As ``xxd`` does it, without its other columns."""
    lines = [raw[i : i + 16].hex(" ", 2) for i in range(0, len(raw), 16)]
    return "\n".join(lines).encode()


WAYS: dict[str, Callable[[bytes], bytes]] = {
    "as it is": bytes,
    "base64": base64.b64encode,
    "base64 for addresses": base64.urlsafe_b64encode,
    "base64 in lines": base64.encodebytes,
    "hex": lambda raw: raw.hex().encode(),
    "HEX": lambda raw: raw.hex().upper().encode(),
    "hex in groups": _grouped,
    "hex with colons": lambda raw: raw.hex(":").encode(),
    "hex in C": lambda raw: ", ".join(f"0x{b:02x}" for b in raw).encode(),
    "hex in a string": lambda raw: "".join(f"\\x{b:02X}" for b in raw).encode(),
    "in an address": lambda raw: quote(raw, safe="").encode(),
    "in a path": lambda raw: quote(raw).encode(),
    "in a whole address": lambda raw: quote(raw, safe=";/?:@&=+$,#").encode(),
    "all escaped": lambda raw: "".join(f"%{b:02X}" for b in raw).encode(),
    "in lines of 10": lambda raw: b"\n".join(raw[i : i + 10] for i in range(0, len(raw), 10)),
}


@pytest.mark.parametrize("way", WAYS)
@pytest.mark.parametrize("before", range(12))
def test_a_login_is_found_wherever_it_is(way: str, before: int) -> None:
    text = b"." * 50 + WAYS[way](b"x" * before + TOKEN.encode() + b"yz") + b"." * 50
    with pytest.raises(LeakError):
        LOGIN.check(stdout=text)


@pytest.mark.parametrize("way", WAYS)
def test_any_16_characters_of_it_are_enough(way: str) -> None:
    for start in range(len(TOKEN) - 15):
        with pytest.raises(LeakError):
            LOGIN.check(stdout=b"?" * (start % 9) + WAYS[way](TOKEN[start : start + 16].encode()))


@pytest.mark.parametrize("way", ["base64", "base64 for addresses", "hex", "HEX"])
@pytest.mark.parametrize("token", [TOKEN, TOKEN[:17], TOKEN[:16]], ids=["long", "17", "16"])
def test_any_16_characters_of_its_other_forms_are_enough(way: str, token: str) -> None:
    form = WAYS[way](token.encode())
    for start in range(len(form) - 15):
        with pytest.raises(LeakError):
            Login("LOGIN", token).check(stdout=form[start : start + 16])


def test_fewer_are_not() -> None:
    for start in range(len(TOKEN) - 14):
        LOGIN.check(stdout=b"?" * (start % 9) + TOKEN[start : start + 15].encode() + b"?")


@pytest.mark.parametrize("other", ["sk-ant-abc", "ya29.abc", "eyJhbGciOiJSUzI1NiJ9.eyJ"])
@pytest.mark.parametrize("before", ["", "key: ", '"', "auth="])
def test_a_login_of_somebody_else_is_found_by_its_beginning(before: str, other: str) -> None:
    with pytest.raises(LeakError):
        LOGIN.check(stdout=f"{before}{other}".encode())


@pytest.mark.parametrize("text", ["sha512-abceyJhbGciOiJSUzI1NiJ9xyz==", "eyJ", "eyJhIjoxfQ=="])
def test_ordinary_base64_is_no_login(text: str) -> None:
    LOGIN.check(stdout=text.encode())


@pytest.mark.parametrize("escaped", ["", "~", "!", "~!/=", "abcdef~!/="])
def test_it_does_not_matter_what_a_tool_escapes(escaped: str) -> None:
    token = "abcdef~ghi!klm/nop=qrst"
    for start in range(len(token) - 15):
        part = token[start : start + 16]
        shown = "".join(f"%{ord(c):02X}" if c in escaped else c for c in part)
        with pytest.raises(LeakError):
            Login("LOGIN", token).check(stdout=shown.encode())


@pytest.mark.parametrize("around", [b"%b", b"0x%b", b"%bxyz", b"0%bx"])
def test_what_is_beside_hex_does_not_hide_it(around: bytes) -> None:
    login = Login("LOGIN", "abcdefghijklmnoPqrstuvwxyz")
    for digits in (b"ijklmnoP".hex(), b"ijklmnoP".hex().upper()):
        with pytest.raises(LeakError):
            login.check(stdout=around % digits.encode())


@pytest.mark.parametrize("style", ["0x%02x", "0X%02X", "0x%02X"])
@pytest.mark.parametrize("after", ["", "xyz", "xab"])
def test_a_list_of_bytes_is_found_whatever_comes_after_it(style: str, after: str) -> None:
    shown = ", ".join(style % byte for byte in b"ijklmnoP") + after
    with pytest.raises(LeakError):
        Login("LOGIN", "abcdefghijklmnoPqrstuvwxyz").check(stdout=shown.encode())


@pytest.mark.parametrize("prefix", ["0x", "0X", "\\x", ""])
def test_16_digits_of_a_list_of_bytes_are_enough(prefix: str) -> None:
    digits = b"abcdefghijklmnop".hex()
    for start in range(len(digits) - 15):
        shown = "".join(
            (f", {prefix}" if i % 2 == 0 and i > start else "") + digits[i]
            for i in range(start, start + 16)
        )
        with pytest.raises(LeakError):
            Login("LOGIN", "abcdefghijklmnop").check(stdout=shown.encode())


def _dump(
    raw: bytes, width: int, cell: Callable[[bytes], str], *, text: bool, indent: str
) -> bytes:
    lines = []
    for at in range(0, len(raw), width):
        row = raw[at : at + width]
        cells = " ".join(cell(row[i : i + 2]) for i in range(0, len(row), 2))
        lines.append(f"{indent}{at:08x}: {cells}" + (f"  {row.decode()}" if text else ""))
    return "\n".join(lines).encode()


@pytest.mark.parametrize("indent", ["", "  ", "\t", "INFO: "])
@pytest.mark.parametrize("before", range(5))
@pytest.mark.parametrize("width", [2, 4, 6, 8, 16])
@pytest.mark.parametrize("tool", ["xxd", "hexdump", "od -c"])
def test_a_dump_shows_it_however_wide_its_lines_are(
    tool: str, width: int, before: int, indent: str
) -> None:
    """Written here, because not every machine has the tools."""
    cells: dict[str, Callable[[bytes], str]] = {
        "xxd": lambda pair: pair.hex(),
        "hexdump": lambda pair: pair[::-1].hex(),
        "od -c": lambda pair: "   ".join(pair.decode()),
    }
    raw = b"x" * before + TOKEN[:16].encode() + b"y" * (before % 2)
    with pytest.raises(LeakError):
        Login("LOGIN", TOKEN[:16]).check(
            stdout=_dump(raw, width, cells[tool], text=tool == "xxd", indent=indent)
        )


def test_a_login_across_two_rows_of_hexdump_is_found() -> None:
    dump = (
        b"00000000  68 65 61 64 65 72 20 74  65 78 74 3a 61 62 63 64  |header text:abcd|\n"
        b"00000010  65 66 67 68                                       |efgh|\n"
    )
    with pytest.raises(LeakError):
        Login("LOGIN", "abcdefghijklmnop").check(stdout=dump)


def test_an_escaped_beginning_is_found_too() -> None:
    with pytest.raises(LeakError):
        LOGIN.check(stdout=b"key=%73k-ant-xyz")


def test_ordinary_words_are_no_beginning() -> None:
    LOGIN.check(stdout=b"they Just work\nthey\nJoin 100% of it")


@pytest.mark.parametrize("before", ["%", "% ", "100%\n", "%2", "%%"])
def test_what_is_before_it_does_not_hide_an_escaped_login(before: str) -> None:
    with pytest.raises(LeakError):
        Login("LOGIN", "ABcdefghijklmno+").check(stdout=f"{before}ABcdefghijklmno%2B".encode())


@pytest.mark.parametrize("width", range(1, 12))
def test_a_list_of_bytes_is_found_wherever_its_lines_end(width: int) -> None:
    shown = ", ".join(f"0x{byte:02x}" for byte in b"abcdefgh")
    lines = "\n".join(shown[i : i + width] for i in range(0, len(shown), width))
    with pytest.raises(LeakError):
        Login("LOGIN", "abcdefghijklmnop").check(stdout=lines.encode())


def test_the_error_tells_where_and_not_what() -> None:
    with pytest.raises(LeakError) as caught:
        LOGIN.check(stdout=b"fine", stderr=TOKEN.encode(), diff=TOKEN.encode())
    assert str(caught.value) == "a login is in stderr and diff of the trial: renew the login"


@pytest.mark.parametrize(
    "token",
    [
        "",
        "short",
        "x" * 15,
        "with a blank in it",
        "x" * 16_385,
        "abcdefghij%2F/klmnopqrst",
        "é" * 20,
    ],
)
def test_what_is_no_login_is_refused_and_not_repeated(token: str) -> None:
    with pytest.raises(ValueError, match="one word") as caught:
        Login("LOGIN", token)
    assert not token or token not in str(caught.value)


@pytest.mark.parametrize("variable", ["", "A=B", "A\n", "a", "A" * 65])
def test_only_a_plain_name_is_a_variable(variable: str) -> None:
    with pytest.raises(ValueError, match="name of a variable"):
        Login(variable, TOKEN)


def test_a_login_does_not_show_itself() -> None:
    assert TOKEN not in repr(LOGIN)


@pytest.mark.parametrize("token", [TOKEN, TOKEN[:16]], ids=["long", "short"])
def test_an_error_that_is_kept_shows_no_part_of_the_login(token: str) -> None:
    login = Login("LOGIN", token)
    with pytest.raises(LeakError) as caught:
        login.check(stdout=b"s3cret " + token.encode())
    frames = [frame for frame, _ in traceback.walk_tb(caught.value.__traceback__)]
    known = repr(
        [f.f_locals for f in frames if f.f_code.co_filename.endswith("evals/trial_login.py")]
    )
    assert "shown" in known
    assert "s3cret" not in known
    assert not [i for i in range(len(token) - 7) if token[i : i + 8] in known]


def _printed(error: BaseException) -> str:
    """With all variables of the module's functions, as some tools for errors do it."""
    frames = [frame for frame, _ in traceback.walk_tb(error.__traceback__)]
    known = [f.f_locals for f in frames if f.f_code.co_filename.endswith("evals/trial_login.py")]
    assert known != []
    return repr(known)


def test_a_login_that_is_refused_is_not_printed() -> None:
    with pytest.raises(ValueError, match="one word") as caught:
        Login("LOGIN", TOKEN + "\n")
    assert TOKEN not in _printed(caught.value)


def test_a_search_that_is_interrupted_keeps_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(text: bytes, parts: set[bytes], _: str) -> bool:
        assert (text, len(parts) > 100) == (b"s3cret", True)
        raise KeyboardInterrupt

    monkeypatch.setattr(trial_login, "_shows", interrupted)
    with pytest.raises(KeyboardInterrupt) as caught:
        LOGIN.check(stdout=b"s3cret")
    printed = _printed(caught.value)
    assert "s3cret" not in printed
    assert not [i for i in range(len(TOKEN) - 7) if TOKEN[i : i + 8] in printed]


def test_as_much_as_a_trial_may_print_is_searched_in_time() -> None:
    line = b"an ordinary line of what an agent says while it works\n"
    text = line * (32 * 1024 * 1024 // len(line))
    started = time.monotonic()
    LOGIN.check(stdout=text)
    assert time.monotonic() - started < 30
