"""Read the body of an answer, and only a whole one.

``http.client`` accepts an answer that ends too early in some places: before a length is reached,
in the last chunk and in the trailer. A part of an answer can be valid JSON, so here every byte of
the frame has to be there, up to the empty line after the last chunk.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from http.client import HTTPResponse
    from io import BufferedIOBase

# Zeros in front mean nothing, and they do not count towards the most digits.
_LENGTH = re.compile(r"0*([0-9]{1,18})")
# Of a chunk. An extension after it means nothing to us.
_SIZE = re.compile(rb"0*([0-9A-Fa-f]{1,15})[ \t]*(;.*)?")
_LONGEST_LINE = 64 * 1024
_MOST_TRAILERS = 100


class NotWholeError(Exception):
    """This is not known to be the whole answer. The message says why."""


def read_whole(response: HTTPResponse, longest: int) -> bytes:
    """The body, if it says where it ends, does end there and is not over ``longest`` bytes."""
    coding = response.getheader("Transfer-Encoding")
    if coding is not None:
        if coding.strip().lower() != "chunked":
            msg = "the answer has a transfer encoding that is not only chunked"
            raise NotWholeError(msg)
        return _chunks(response.fp, longest)
    # Two different lengths are one text with a comma here, and so no number.
    length = response.getheader("Content-Length", "").strip()
    match = _LENGTH.fullmatch(length)
    if match is None:
        msg = "the answer does not say how long it is"
        raise NotWholeError(msg)
    return _exactly(response.fp, _allowed(int(match[1]), longest))


def _allowed(size: int, longest: int) -> int:
    if size > longest:
        msg = "the answer is longer than is read"
        raise NotWholeError(msg)
    return size


def _chunks(source: BufferedIOBase, longest: int) -> bytes:
    body = bytearray()
    while size := _size(_line(source)):
        body += _exactly(source, _allowed(size, longest - len(body)))
        if _line(source):
            msg = "a chunk of the answer is longer than it says"
            raise NotWholeError(msg)
    # One more, for the empty line.
    for _ in range(_MOST_TRAILERS + 1):
        if not _line(source):
            return bytes(body)
    msg = "the answer has too many trailers"
    raise NotWholeError(msg)


def _size(line: bytes) -> int:
    match = _SIZE.fullmatch(line)
    if match is None:
        msg = "a chunk of the answer does not say how long it is"
        raise NotWholeError(msg)
    return int(match[1], 16)


def _line(source: BufferedIOBase) -> bytes:
    line = source.readline(_LONGEST_LINE)
    if not line.endswith(b"\r\n"):
        msg = "the answer was cut off"
        raise NotWholeError(msg)
    return line[:-2]


def _exactly(source: BufferedIOBase, size: int) -> bytes:
    raw = source.read(size)
    if len(raw) != size:
        msg = "the answer was cut off"
        raise NotWholeError(msg)
    return raw
