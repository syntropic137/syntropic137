"""Whether a PNG file can be read, and whether there is anything on it."""

from __future__ import annotations

import struct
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


def test_the_number_is_only_in_the_points() -> None:
    picture = number_png("0123456789")
    check_png(picture)
    assert b"0123" not in picture
    assert number_png("111111") != number_png("111112")
