"""Take the pictures and videos that a tool leaves, and hand them to the agent by digest.

What they show comes from code that an agent wrote, and we see more than the agent does. So nothing
here writes into a workspace, follows a link or decodes a file. Every file is copied first, and
only the copy is checked, named and sent (ADR-082, D7).
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import re
import stat
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.sockets import Attachment, holding
from syn_recipe.tool_files import Outbox

if TYPE_CHECKING:
    from collections.abc import Iterator
    from typing import BinaryIO

    from syn_recipe.runtime.hook_dispatch import JsonObject

_MIB = 1024 * 1024
_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
}
# As much of a file as its type is read from.
_START = 64
# Matroska begins like WebM. The field for the kind of document, in the first element, says which.
_EBML, _IS_WEBM = b"\x1a\x45\xdf\xa3", b"\x42\x82\x84webm"
# HEIC, AVIF and QuickTime have the same box in front, with another brand in it.
_MP4_BRANDS = frozenset(
    {b"isom", b"mp41", b"mp42", b"avc1", b"M4V ", b"dash", *(b"iso%d" % n for n in range(2, 10))}
)
# Without O_NONBLOCK a pipe would hold us until somebody writes to it.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


@dataclass(frozen=True)
class Limits:
    files: int = 20
    file_bytes: int = 16 * _MIB
    call_bytes: int = 64 * _MIB
    # What is kept for one job. The same bytes again take no more room.
    job_bytes: int = 256 * _MIB
    # At this a running tool is stopped.
    stop_bytes: int = 128 * _MIB
    stop_entries: int = 1000


class _NotTakenError(Exception):
    """Why no file of this call is returned. It names a file only if the name is a plain one."""


@dataclass(frozen=True)
class Kept:
    name: str
    type: str
    size: int
    digest: str

    def as_json(self) -> JsonObject:
        return {"name": self.name, "type": self.type, "size": self.size, "sha256": self.digest}


@dataclass(frozen=True)
class Returned:
    """What came of collecting the files of a call: all of them, which can be none, or a refusal."""

    files: tuple[Kept, ...] = ()
    refused: str = ""

    def as_json(self) -> JsonObject:
        """One of two keys, so that no files and a refusal never look the same."""
        if self.refused:
            return {"refused": self.refused}
        return {"files": [file.as_json() for file in self.files]}


def _is_webm(start: bytes) -> bool:
    """Only what is in the first element counts. Its size begins with as many zero bits as it has
    more bytes."""
    if not start.startswith(_EBML) or len(start) < 5 or not start[4]:
        return False
    begin = 4 + 9 - start[4].bit_length()
    size = int.from_bytes(start[4:begin]) & ((1 << 7 * (begin - 4)) - 1)
    return _IS_WEBM in start[begin : begin + size]


def type_of(start: bytes) -> str:
    """By the first bytes. Empty for anything that is not one of the four."""
    if start.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if start.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if _is_webm(start[:_START]):
        return "video/webm"
    if start[4:8] == b"ftyp" and start[8:12] in _MP4_BRANDS:
        return "video/mp4"
    return ""


def _names_in(here: int, most: int) -> list[str]:
    names: list[str] = []
    # Opened again: ``here`` is older than the files, and btrfs lists only what was there when a
    # directory was opened.
    with holding(Path(), here) as now, os.scandir(now) as entries:
        for entry in entries:
            if len(names) == most:
                msg = f"there are more than {most} files"
                raise _NotTakenError(msg)
            if not _NAME.fullmatch(entry.name):
                # Not repeated: it can say anything.
                msg = "a file has a name that is not allowed"
                raise _NotTakenError(msg)
            names.append(entry.name)
    return sorted(names)


@contextlib.contextmanager
def _opened(name: str, here: int) -> Iterator[int]:
    try:
        file = os.open(name, _FILE, dir_fd=here)
    except OSError as err:
        # A link, a socket, a closed file, or one that is gone again.
        msg = f"{name} is not a regular file that can be read"
        raise _NotTakenError(msg) from err
    try:
        yield file
    finally:
        os.close(file)


def _state(file: int, name: str) -> tuple[int, int]:
    """Of the open file, not of whatever has the name by now."""
    about = os.fstat(file)
    # With a second name it is also a file somewhere else.
    if not stat.S_ISREG(about.st_mode) or about.st_nlink != 1:
        msg = f"{name} is not a regular file of its own"
        raise _NotTakenError(msg)
    return about.st_size, about.st_mtime_ns


def _copied(file: int, copy: BinaryIO, most: int) -> tuple[int, str, bytes]:
    """Size, digest and first bytes of the copy. Never more than one byte too many, also from a
    file that grows while it is read."""
    digest, size, start = hashlib.sha256(), 0, b""
    while part := os.read(file, min(_MIB, most + 1 - size)):
        if len(start) < _START:
            start = (start + part)[:_START]
        digest.update(part)
        copy.write(part)
        size += len(part)
    return size, digest.hexdigest(), start


def _take(name: str, here: int, target: Path, room: int, limits: Limits) -> Kept:
    """``room`` is what the call has left. Only what was read counts, whatever comes later."""
    with _opened(name, here) as file, target.open("xb") as copy:
        before = _state(file, name)
        size, digest, start = _copied(file, copy, min(room, limits.file_bytes))
        if size > limits.file_bytes:
            msg = f"{name} is larger than {limits.file_bytes} bytes"
            raise _NotTakenError(msg)
        if size > room:
            msg = f"together they are larger than {limits.call_bytes} bytes"
            raise _NotTakenError(msg)
        kind = type_of(start)
        if not kind or _TYPES.get(Path(name).suffix) != kind:
            msg = f"{name} is not a PNG, JPEG, WebM or MP4 file with the name of one"
            raise _NotTakenError(msg)
        if _state(file, name) != before:
            msg = f"{name} was still being written"
            raise _NotTakenError(msg)
    return Kept(name, kind, size, digest)


@dataclass
class Files:
    """What the tools of one job returned, each file under its SHA-256."""

    # In the job's own directory. Made when the first call may return files.
    place: Path
    limits: Limits = field(default_factory=Limits)
    # Digest and size of what is kept.
    _kept: dict[str, int] = field(default_factory=dict)
    # What the agent was told of. It can have nothing else.
    _offered: set[str] = field(default_factory=set)
    _storing: threading.Lock = field(default_factory=threading.Lock)

    @contextlib.contextmanager
    def receiving(self) -> Iterator[Drop]:
        self.place.mkdir(mode=0o700, exist_ok=True)
        # Somebody may still be writing there. That must not end the job.
        with (
            tempfile.TemporaryDirectory(
                prefix="tool-files-", dir=self.place.parent, ignore_cleanup_errors=True
            ) as new,
            holding(Path(new)) as here,
        ):
            limits = self.limits
            yield Drop(self, here, Outbox(Path(new), limits.stop_bytes, limits.stop_entries))

    def keep(self, here: int) -> tuple[Kept, ...]:
        """Every file in the directory, or an error and none."""
        with tempfile.TemporaryDirectory(prefix="new-", dir=self.place) as tmp:
            kept: list[Kept] = []
            room = self.limits.call_bytes
            for name in _names_in(here, self.limits.files):
                kept.append(_take(name, here, Path(tmp, name), room, self.limits))
                room -= kept[-1].size
            with self._storing:
                new = {file.digest: file.size for file in kept if file.digest not in self._kept}
                if sum(self._kept.values()) + sum(new.values()) > self.limits.job_bytes:
                    msg = "this job has no room for more files"
                    raise _NotTakenError(msg)
                try:
                    for file in kept:
                        Path(tmp, file.name).replace(self.place / file.digest)
                except OSError:
                    self._remove(new)
                    raise
                self._kept |= new
        return tuple(kept)

    def _remove(self, new: dict[str, int]) -> None:
        """What a call placed that then failed. What stays all the same still takes room."""
        for digest, size in new.items():
            try:
                (self.place / digest).unlink(missing_ok=True)
            except OSError:
                self._kept[digest] = size

    def offer(self, returned: Returned) -> None:
        """Only once the call is on record."""
        self._offered.update(file.digest for file in returned.files)

    def find(self, digest: str) -> Attachment | None:
        """A path is made only of a digest that we worked out ourselves.

        Other programs run as the same user, so the file is checked again. What is sent is a copy
        without a name, which nobody can open in between."""
        if digest not in self._offered:
            return None
        copy = tempfile.TemporaryFile(dir=self.place)  # noqa: SIM115 - whoever sends it closes it
        try:
            with (self.place / digest).open("rb") as file:
                size, found, _ = _copied(file.fileno(), copy, self._kept[digest])
            copy.seek(0)
        except OSError:
            found, size = "", 0
        if found != digest:
            copy.close()
            return None
        return Attachment(copy, size)


@dataclass(frozen=True)
class Drop:
    """The directory of one call, held open, so that nothing can take its place."""

    files: Files
    here: int
    outbox: Outbox

    def taken(self) -> Returned:
        """Whatever the verdict is, and without any effect on it."""
        if self.outbox.problem:
            return Returned(refused=self.outbox.problem)
        try:
            return Returned(self.files.keep(self.here))
        except _NotTakenError as err:
            return Returned(refused=str(err))
        except OSError:
            return Returned(refused="the broker could not keep the files")
