"""A walkthrough video is a typed, binary artifact, not octet-stream (gap G8).

The bytes decide first (their container signature), the extension second,
exactly as for images (#990).
"""

from __future__ import annotations

import pytest

from syn_domain.contexts.artifacts._shared.value_objects import ContentType

pytestmark = pytest.mark.unit

# The first bytes Playwright's recorder writes: EBML magic, then a header
# whose DocType is "webm". Never valid UTF-8 (0xdf 0xa3).
_WEBM = b"\x1a\x45\xdf\xa3\x9f\x42\x86\x81\x01\x42\xf7\x81\x01\x42\xf2\x81\x04\x42\xf3\x81\x08\x42\x82\x84webm\x00"
# An ISO-BMFF box header: size, then `ftyp`, then the major brand.
_MP4 = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41\xff\xfe"
# Matroska that is not WebM: same magic, DocType "matroska".
_MKV = b"\x1a\x45\xdf\xa3\x9f\x42\x82\x88matroska\xff"


@pytest.mark.parametrize(
    ("data", "path", "expected"),
    [
        (_WEBM, "walkthrough/walkthrough.webm", ContentType.VIDEO_WEBM),
        (_WEBM, None, ContentType.VIDEO_WEBM),
        (_MP4, "walkthrough.mp4", ContentType.VIDEO_MP4),
        (_MP4, "renamed.bin", ContentType.VIDEO_MP4),
        (b"\xff\xfe\x00 not a known signature", "clip.webm", ContentType.VIDEO_WEBM),
        (_MKV, "clip.mkv", ContentType.APPLICATION_OCTET_STREAM),
    ],
)
def test_video_is_recognised_by_signature_then_extension(
    data: bytes, path: str | None, expected: ContentType
) -> None:
    assert ContentType.of(data, path) is expected


@pytest.mark.parametrize("video", [ContentType.VIDEO_WEBM, ContentType.VIDEO_MP4])
def test_video_is_binary_so_it_is_served_only_by_raw(video: ContentType) -> None:
    assert video.is_binary


def test_text_named_like_a_video_stays_text() -> None:
    """An extension alone never makes valid text binary (#990's rule)."""
    assert ContentType.of(b"just notes", "notes.webm") is ContentType.TEXT_MARKDOWN
