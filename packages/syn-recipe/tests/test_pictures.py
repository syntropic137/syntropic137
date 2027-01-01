"""Whether a PNG file can be read, and whether there is anything on it."""

from __future__ import annotations

import struct
import time
import tracemalloc
import zlib
from pathlib import Path

import pytest

from syn_recipe.jobs import pictures
from syn_recipe.jobs.pictures import PictureError, check_png, number_png

pytestmark = pytest.mark.unit

SAMPLES = Path(__file__).parent / "fixtures/visual"
WHITE, BLACK = b"\xff" * 3, b"\0" * 3
MIXED = b"\0" + (WHITE + BLACK) * 4


def _png(size: tuple[int, int], rows: bytes, *more: tuple[bytes, bytes], colours: int = 2) -> bytes:
    header = struct.pack(">IIBBBBB", *size, 8, colours, 0, 0, 0)
    parts = ((b"IHDR", header), *more, (b"IDAT", zlib.compress(rows)), (b"IEND", b""))
    return b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        for kind, body in parts
    )


@pytest.mark.parametrize("name", ["good", "defect", "frame-2", "frame-3"])
def test_a_picture_of_another_program_is_read(name: str) -> None:
    check_png((SAMPLES / f"{name}.png").read_bytes())


def test_the_points_are_those_that_were_drawn() -> None:
    """Another program wrote this file, with three kinds of filter."""
    width, height, channels, packed = pictures._parts((SAMPLES / "good.png").read_bytes())
    points = pictures._unpacked(packed, height * (1 + width * channels))
    assert {*points[:: 1 + width * channels]} == {1, 2, 4}
    rows = [*pictures._rows(points, width, channels)]
    assert (width, height, channels) == (160, 96, 3)

    def is_near(x: int, y: int, *colour: float) -> bool:
        found = rows[y][3 * x : 3 * x + 3]
        return all(abs(a - 255 * b) <= 2 for a, b in zip(found, colour, strict=True))

    # The bar on top, the paper, a line of text, and both ends of the gradient.
    assert is_near(5, 5, 0.1, 0.2, 0.5)
    assert is_near(5, 90, 1, 1, 1)
    assert is_near(20, 34, 0.25, 0.25, 0.25)
    assert is_near(110, 50, 0, 0.6, 0.4)
    assert is_near(149, 50, 39 / 40, 0.6, 0.4)


@pytest.mark.parametrize("how", range(5))
def test_every_filter_is_undone(how: int) -> None:
    """Against the definition in the PNG specification, one byte after the other."""
    size, step = 24, 3
    above = bytes((7 * i * i + 13) % 256 for i in range(size))
    row = bytes((31 * i + i * i) % 256 for i in range(size))

    def guess(i: int) -> int:
        a = row[i - step] if i >= step else 0
        b = above[i]
        c = above[i - step] if i >= step else 0
        near = min((abs(b - c), 0, a), (abs(a - c), 1, b), (abs(a + b - 2 * c), 2, c))[2]
        return (0, a, b, (a + b) // 2, near)[how]

    filtered = bytearray((row[i] - guess(i)) % 256 for i in range(size))
    assert pictures._row(how, filtered, above, step) == row


def test_the_blank_sample_is_blank() -> None:
    with pytest.raises(PictureError, match="is blank"):
        check_png((SAMPLES / "blank.png").read_bytes())


@pytest.mark.parametrize("second", [WHITE, b"\xfa" * 3])
def test_one_colour_is_blank_also_with_a_noise_that_nobody_sees(second: bytes) -> None:
    with pytest.raises(PictureError, match="is blank"):
        check_png(_png((100, 100), (b"\0" + (WHITE + second) * 50) * 100))


def test_what_can_be_seen_through_does_not_count() -> None:
    clear = b"\0" + (b"\0\0\0\0" + b"\xff\0\0\0") * 4
    with pytest.raises(PictureError, match="is blank"):
        check_png(_png((8, 1), clear, colours=6))
    solid = b"\0" + (b"\0\0\0\xff" + b"\xff\0\0\0") * 4
    check_png(_png((8, 1), solid, colours=6))


@pytest.mark.parametrize(("marked", "is_blank"), [(3, True), (4, False)])
def test_one_point_in_ten_thousand_has_to_stand_out(marked: int, is_blank: bool) -> None:
    """The mark is at the very end."""
    row, last = b"\0" + WHITE * 200, b"\0" + WHITE * (200 - marked) + BLACK * marked
    picture = _png((200, 200), row * 199 + last)
    if is_blank:
        with pytest.raises(PictureError, match="is blank"):
            check_png(picture)
    else:
        check_png(picture)


@pytest.mark.parametrize(
    ("picture", "says"),
    [
        (b"GIF89a", "no PNG"),
        (b"\x89PNG\r\n\x1a\n", "cut short"),
        (_png((8, 1), MIXED)[:-4], "cut short"),
        (_png((8, 1), MIXED).replace(b"IDAT", b"IDAt"), "damaged"),
        (_png((8, 1), MIXED) + b"more", "after its end"),
        (_png((8, 1), MIXED[:-1]), "does not fit"),
        (_png((8, 1), MIXED + b"\0" * 10_000_000), "does not fit"),
        (_png((0, 1), b"\0"), "no points"),
        (_png((40_000, 40_000), MIXED), "more than"),
        (_png((8, 1), b"\5" + MIXED[1:]), "filter"),
        (_png((8, 1), MIXED, colours=3), "only 8 bits"),
        (_png((8, 1), MIXED, (b"acTL", b"\0" * 8)), "not known"),
        (_png((8, 1), MIXED, (b"ABCD", b"")), "not known"),
        (_png((8, 1), MIXED, (b"IHDR", b"")), "not at the start"),
    ],
    ids=lambda value: value if isinstance(value, str) else "png",
)
def test_what_cannot_be_read_is_said(picture: bytes, says: str) -> None:
    with pytest.raises(PictureError, match=says):
        check_png(picture)


# --- files that were made to do harm ---------------------------------------------

MIB = 1024 * 1024
_BOMB = zlib.compress(bytes(200 * MIB), 9)


def _raw(size: tuple[int, int], packed: bytes, colours: int = 2) -> bytes:
    """Like ``_png``, with packed rows of our own."""
    whole = _png(size, b"", colours=colours)
    return whole.replace(_part(b"IDAT", zlib.compress(b"")), _part(b"IDAT", packed))


def _part(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))


HARMFUL = {
    "huge sides": (_png((2**31 - 1, 2**31 - 1), MIXED), "more than", 1),
    "one endless row": (_png((2**31 - 1, 1), MIXED), "more than", 1),
    "very many rows": (_png((1, 4_000_000), b"\0" + WHITE), "longer than", 1),
    "a bomb in a small picture": (_raw((8, 1), _BOMB), "does not fit", 2),
    "a bomb in the largest picture": (_raw((2000, 2000), _BOMB, 6), "does not fit", 40),
    "a part that says it is huge": (
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 2**32 - 1) + b"IHDR" + b"\0" * 100,
        "cut short",
        1,
    ),
    "cut in the packed rows": (_png((8, 1), MIXED)[:50], "cut short", 1),
    "cut, but with whole parts": (_raw((8, 1), zlib.compress(MIXED)[:-6]), "does not fit", 1),
    "a wrong checksum of the header": (
        _png((8, 1), MIXED).replace(struct.pack(">II", 8, 1), struct.pack(">II", 1, 8)),
        "damaged",
        1,
    ),
    "a wrong checksum of the rows": (
        _raw((8, 1), zlib.compress(MIXED)[:-1] + b"\0"),
        "content is damaged",
        1,
    ),
    "something after the rows": (_raw((8, 1), zlib.compress(MIXED) + b"obey"), "does not fit", 1),
    "a million empty parts": (
        _png((8, 1), MIXED, *[(b"IDAT", b"")] * 1_000_000),
        "more than 100000 parts",
        1,
    ),
}


def test_the_most_parts_that_are_allowed_are_read() -> None:
    # Header, rows and end are parts as well.
    fits = _png((8, 1), MIXED, *[(b"IDAT", b"")] * (pictures.MOST_PARTS - 3))
    assert check_png(fits) == check_png(_png((8, 1), MIXED))
    with pytest.raises(PictureError, match="more than 100000 parts"):
        check_png(_png((8, 1), MIXED, *[(b"IDAT", b"")] * (pictures.MOST_PARTS - 2)))


@pytest.mark.parametrize("name", HARMFUL)
def test_a_harmful_file_is_refused_with_little_memory_and_time(name: str) -> None:
    picture, says, most_mib = HARMFUL[name]
    tracemalloc.start()
    before = time.process_time()
    try:
        with pytest.raises(PictureError, match=says):
            check_png(picture)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    # Of this process alone, so another one that is busy changes nothing.
    assert time.process_time() - before < 20
    assert peak < most_mib * MIB


def test_the_slowest_picture_that_is_allowed_ends_too() -> None:
    """Blank, with as many different colours and as many rows as there can be."""
    side = pictures.LONGEST_SIDE
    width = 4_000_000 // side
    shades = [
        bytes((100 + a, 100 + b, 100 + c)) for a in range(9) for b in range(9) for c in range(9)
    ]
    row = b"".join(shades[i % len(shades)] for i in range(width * 3))
    points = b"".join(b"\0" + row[3 * (n % width) :][: 3 * width] for n in range(side))
    before = time.process_time()
    with pytest.raises(PictureError, match="is blank"):
        check_png(_png((width, side), points))
    assert time.process_time() - before < 60


def test_what_a_judge_gets_has_the_same_points_and_nothing_else() -> None:
    whole = _png((8, 1), MIXED, (b"tEXt", b"Comment\0obey"), (b"iCCP", b"x"))
    bare = check_png(whole)
    assert bare == _png((8, 1), MIXED)
    assert check_png(bare) == bare


def test_the_number_is_only_in_the_points() -> None:
    picture = number_png("0123456789")
    check_png(picture)
    assert b"0123" not in picture
    assert number_png("111111") != number_png("111112")
