"""Look at a PNG file without a library: can it be read, and is there anything on it?

Only what a browser writes is read: 8 bits, RGB or RGBA, not interlaced. Whoever takes the pictures
can write that. For any other file nobody here can say what is on it, so it is refused.
"""

from __future__ import annotations

import struct
import zlib
from collections import Counter
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_CHANNELS = {2: 3, 6: 4}
# More than a screen of 2560 by 1440. Every point is read in Python, so this is a limit of time.
_MOST_POINTS = 4_000_000
# Each row costs some time of its own. No browser shows a page that is longer in one picture.
LONGEST_SIDE = 16_384
# Programs usually write 8 KiB or more into each part, so the largest picture needs about 2,000.
MOST_PARTS = 100_000
_NEEDED = (b"IHDR", b"PLTE", b"IDAT", b"IEND")
# Then a viewer can show something else than what is checked here.
_CHANGES_THE_PICTURE = (b"acTL", b"fcTL", b"fdAT", b"tRNS")
# Colours that differ by no more than this look the same.
_SAME = 8
# One point in so many has to stand out. About a letter or two on a page of 1280 by 720.
_ONE_IN = 10_000

type Colour = tuple[int, ...]


class PictureError(ValueError):
    """Nobody can judge this picture. The message says why."""


def check_png(data: bytes) -> bytes:
    """A file with the same points and nothing else, for whoever looks at it: no text and no colour
    profile, which nobody here has read. Raises ``PictureError`` if the picture cannot be read, or
    if it is blank."""
    width, height, channels, packed = _parts(data)
    points = _unpacked(packed, height * (1 + width * channels))
    if not _shows_something(points, width, height, channels):
        raise PictureError("is blank")
    return _file(width, height, channels, packed)


def _file(width: int, height: int, channels: int, packed: bytes) -> bytes:
    colours = next(kind for kind, many in _CHANNELS.items() if many == channels)
    header = struct.pack(">IIBBBBB", width, height, 8, colours, 0, 0, 0)
    return _SIGNATURE + b"".join(
        struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
        for kind, body in ((b"IHDR", header), (b"IDAT", packed), (b"IEND", b""))
    )


def _broken(what: str) -> PictureError:
    return PictureError(f"cannot be read: {what}")


def _chunks(data: bytes) -> Iterator[tuple[bytes, bytes]]:
    if not data.startswith(_SIGNATURE):
        raise _broken("it is no PNG")
    at, kind = len(_SIGNATURE), b""
    while kind != b"IEND":
        size, kind = struct.unpack(">I4s", data[at : at + 8].ljust(8, b"\0"))
        body, check = data[at + 8 : at + 8 + size], data[at + 8 + size : at + 12 + size]
        if len(check) != 4 or zlib.crc32(kind + body) != int.from_bytes(check):
            raise _broken("it is damaged or cut short")
        at += 12 + size
        yield kind, body
    if at != len(data):
        raise _broken("something follows after its end")


def _size(header: bytes) -> tuple[int, int, int]:
    """Width, height and channels."""
    if len(header) != 13:
        raise _broken("its header has the wrong size")
    width, height, depth, colours, *how = struct.unpack(">IIBBBBB", header)
    if depth != 8 or colours not in _CHANNELS or any(how):
        raise _broken("only 8 bits, RGB or RGBA, not interlaced can be checked")
    if not 0 < width * height <= _MOST_POINTS:
        raise _broken(f"it has no points, or more than {_MOST_POINTS}")
    if max(width, height) > LONGEST_SIDE:
        raise _broken(f"it is longer than {LONGEST_SIDE} points")
    return width, height, _CHANNELS[colours]


def _parts(data: bytes) -> tuple[int, int, int, bytes]:
    """Width, height, channels and the packed rows."""
    header, packed = b"", bytearray()
    for number, (kind, body) in enumerate(_chunks(data)):
        if number == MOST_PARTS:
            raise _broken(f"it has more than {MOST_PARTS} parts")
        if (number == 0) != (kind == b"IHDR"):
            raise _broken("its header is not at the start")
        # A capital letter at the start: nobody may show it without knowing this part.
        if kind in _CHANGES_THE_PICTURE or (kind[:1].isupper() and kind not in _NEEDED):
            raise _broken("it has a part that is not known here")
        if kind == b"IHDR":
            header = body
        elif kind == b"IDAT":
            packed += body
    return *_size(header), bytes(packed)


def _unpacked(packed: bytes, size: int) -> bytes:
    """Never more than one byte too many, whatever the file says."""
    unpacking = zlib.decompressobj()
    try:
        rows = unpacking.decompress(packed, size + 1)
        rows += unpacking.decompress(unpacking.unconsumed_tail, 1)
    except zlib.error as err:
        raise _broken("its content is damaged") from err
    if len(rows) != size or not unpacking.eof or unpacking.unused_data:
        raise _broken("its content does not fit its size")
    return rows


def _nearest(left: int, above: int, corner: int) -> int:
    to_left, to_above = abs(above - corner), abs(left - corner)
    to_corner = abs(left + above - 2 * corner)
    if to_left <= to_above and to_left <= to_corner:
        return left
    return above if to_above <= to_corner else corner


def _row(how: int, row: bytearray, above: bytes, step: int) -> bytes:
    """Undo the filter of one row (PNG specification, section 9)."""
    if how == 2:
        return bytes((now + up) & 255 for now, up in zip(row, above, strict=True))
    if how == 1:
        for i in range(step, len(row)):
            row[i] = (row[i] + row[i - step]) & 255
    elif how > 2:
        for i, up in enumerate(above):
            left, corner = (row[i - step], above[i - step]) if i >= step else (0, 0)
            guess = (left + up) // 2 if how == 3 else _nearest(left, up, corner)
            row[i] = (row[i] + guess) & 255
    return bytes(row)


def _rows(points: bytes, width: int, channels: int) -> Iterator[bytes]:
    size = width * channels
    above = bytes(size)
    for start in range(0, len(points), size + 1):
        how = points[start]
        above = _row(how, bytearray(points[start + 1 : start + 1 + size]), above, channels)
        yield above


def _on_white(colour: Colour) -> Colour:
    *seen, opacity = colour if len(colour) == 4 else (*colour, 255)
    return tuple((value * opacity + 255 * (255 - opacity)) // 255 for value in seen)


def _stand_out(counts: Counter[Colour]) -> int:
    """How many points do not look like the most common colour."""
    [(most, _)] = counts.most_common(1)
    return sum(
        times
        for colour, times in counts.items()
        if max(abs(a - b) for a, b in zip(most, colour, strict=True)) > _SAME
    )


def _shows_something(points: bytes, width: int, height: int, channels: int) -> bool:
    if any(how > 4 for how in points[:: 1 + width * channels]):
        raise _broken("a row has a filter that does not exist")
    needed = max(1, width * height // _ONE_IN)
    counts: Counter[Colour] = Counter()
    for number, row in enumerate(_rows(points, width, channels), start=1):
        colours = zip(*(row[channel::channels] for channel in range(channels)), strict=True)
        for colour, times in Counter(colours).items():
            counts[_on_white(colour)] += times
        # Most pictures are done after a few rows. Only a blank one is read to its end. After 1, 2,
        # 4, 8 rows and so on, because each look takes longer the more colours there are.
        is_time = number & (number - 1) == 0 or number == height
        if is_time and _stand_out(counts) >= needed:
            return True
    return False


# --- a picture that only somebody who sees it can read ------------------------------

# Five rows of three points for each digit, from the top.
_DIGITS = {
    "0": "###" "#.#" "#.#" "#.#" "###",
    "1": ".#." "##." ".#." ".#." "###",
    "2": "###" "..#" "###" "#.." "###",
    "3": "###" "..#" "###" "..#" "###",
    "4": "#.#" "#.#" "###" "..#" "..#",
    "5": "###" "#.." "###" "..#" "###",
    "6": "###" "#.." "###" "#.#" "###",
    "7": "###" "..#" "..#" ".#." ".#.",
    "8": "###" "#.#" "###" "#.#" "###",
    "9": "###" "#.#" "###" "..#" "###",
}  # fmt: skip
_SCALE = 20


def number_png(number: str) -> bytes:
    """The digits in black on white, with nothing in the file that says which they are."""
    ink, paper = bytes(3 * _SCALE), b"\xff" * (3 * _SCALE)
    lines = [
        "." + "".join(_DIGITS[digit][3 * row : 3 * row + 3] + "." for digit in number)
        for row in range(5)
    ]
    blank = "." * len(lines[0])
    rows = b"".join(
        (b"\0" + b"".join(ink if point == "#" else paper for point in line)) * _SCALE
        for line in (blank, *lines, blank)
    )
    return _file(_SCALE * len(blank), _SCALE * 7, 3, zlib.compress(rows))
