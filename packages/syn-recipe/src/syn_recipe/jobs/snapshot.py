"""Copy an agent's files while the agent may still be changing them.

The agent shares a directory with us, but it sees only that directory and we see much more. If git
read the files where they are, the agent could put a link in the place of a directory at the right
moment. Git would then read our files, and the agent could build them and look. So every directory
and file is opened from the one above it, never through a link, and git sees only the copy.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.trees import BadFilesError, git

if TYPE_CHECKING:
    from collections.abc import Iterator

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# Without O_NONBLOCK a pipe would hold us until somebody writes to it.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_CHUNK = 1024 * 1024
# For one look at the rules. A pattern can be written to take forever.
_RULES_LIMIT_S = 60
# These say something about our own machine, not about the agent's files.
_OURS = (errno.ENOSPC, errno.EDQUOT, errno.EMFILE, errno.ENFILE, errno.EIO, errno.ENOMEM)


@dataclass(frozen=True)
class Limits:
    """What git ignores does not count, except for its name."""

    entries: int = 200_000
    total_bytes: int = 2 * 1024**3
    depth: int = 100


@dataclass(frozen=True)
class Shared:
    """An agent's project at ``inside``, in the directory ``root`` that the agent can write to."""

    root: Path
    inside: str
    limits: Limits = field(default_factory=Limits)

    @contextlib.contextmanager
    def copied(self, clone: Path, base: str, place: Path) -> Iterator[Copy]:
        """Its files as they are now, without what a ``.gitignore`` keeps out of a commit."""
        with tempfile.TemporaryDirectory(prefix="files-", dir=place) as tmp:
            copy = Copy(Path(tmp, "tree"), self.limits)
            copy.tree.mkdir()
            env = {
                "GIT_DIR": git("rev-parse", "--absolute-git-dir", cwd=clone),
                "GIT_INDEX_FILE": str(Path(tmp, "index")),
                "GIT_WORK_TREE": str(copy.tree),
            }
            git("read-tree", base, cwd=clone, env=env)
            with _opened(self.root, self.inside) as top:
                copy.fill(top, env)
            yield copy


@contextlib.contextmanager
def _opened(root: Path, inside: str) -> Iterator[int]:
    """The directory at ``inside``. Only ``root`` itself may be reached through a link."""
    here = os.open(root, _DIRECTORY & ~os.O_NOFOLLOW)
    try:
        for name in Path(inside).parts:
            here = _step(here, name)
        yield here
    except OSError as err:
        if err.errno in _OURS:
            raise
        msg = "the directory of these files is gone or closed"
        raise BadFilesError(msg) from err
    finally:
        os.close(here)


def _step(above: int, name: str) -> int:
    below = os.open(name, _DIRECTORY, dir_fd=above)
    os.close(above)
    return below


@dataclass
class Copy:
    tree: Path
    limits: Limits
    # What a .gitignore kept out, for people to read. A whole directory is one entry.
    left_out: list[str] = field(default_factory=list)
    _entries: int = 0
    _bytes: int = 0

    def fill(self, top: int, env: dict[str, str]) -> None:
        """One level of directories after the other, so that nothing in an ignored one is read."""
        level = [""]
        for _ in range(self.limits.depth):
            files = [file for place in level for file in self._list(top, place)]
            ignored = self._ignored(env)
            for name in files:
                if name not in ignored:
                    self._copy_file(top, name)
            level = [name for name in self._below(level) if name not in ignored]
            if not level:
                return
        msg = f"directories more than {self.limits.depth} deep cannot be submitted"
        raise BadFilesError(msg)

    def _list(self, top: int, place: str) -> list[str]:
        """Make every directory and link of ``place``, and an empty file for each of its files."""
        files: list[str] = []
        with _reading(top, place) as here:
            for name in sorted(os.listdir(here)):  # noqa: PTH208
                self._count_entry()
                path = os.path.join(place, name)  # noqa: PTH118
                if name == ".git":
                    self._skip_repository(place)
                elif self._make(here, name, self.tree / path):
                    files.append(path)
            for path in files:
                # The rules for this level have to be there before git is asked about it.
                if path.rpartition("/")[2] == ".gitignore":
                    self._copy_file(top, path)
        return files

    def _count_entry(self) -> None:
        self._entries += 1
        if self._entries > self.limits.entries:
            msg = f"more than {self.limits.entries} files cannot be submitted"
            raise BadFilesError(msg)

    @staticmethod
    def _skip_repository(place: str) -> None:
        """The project's own history is not submitted. One further down would hide its files."""
        if place:
            msg = f"{place} is a repository of its own, whose files would not be submitted"
            raise BadFilesError(msg)

    @staticmethod
    def _make(here: int, name: str, target: Path) -> bool:
        """Whether it is a file, whose content is still to be copied."""
        try:
            mode = os.stat(name, dir_fd=here, follow_symlinks=False).st_mode
            if stat.S_ISLNK(mode):
                target.symlink_to(os.readlink(name, dir_fd=here))
        except FileNotFoundError:
            # Removed in the meantime.
            return False
        if stat.S_ISDIR(mode):
            target.mkdir()
        elif stat.S_ISREG(mode):
            target.touch()
            return True
        # Git has no way to store anything else, such as a socket or a pipe.
        return False

    def _ignored(self, env: dict[str, str]) -> set[str]:
        """Which of the names so far git keeps out. Such directories are empty here."""
        how = ("--others", "--ignored", "--exclude-standard", "--directory", "-z")
        try:
            said = git("ls-files", *how, cwd=self.tree, env=env, limit_s=_RULES_LIMIT_S)
        except subprocess.TimeoutExpired as err:
            msg = "git cannot apply the .gitignore files in reasonable time"
            raise BadFilesError(msg) from err
        found = {name.rstrip("/") for name in said.split("\0") if name}
        for name in sorted(found):
            path = self.tree / name
            if path.is_dir() and not path.is_symlink():
                path.rmdir()
            else:
                path.unlink()
        self.left_out += sorted(found)
        return found

    def _below(self, level: list[str]) -> list[str]:
        """The directories in those of this level that are still here."""
        return [
            os.path.join(place, entry.name)  # noqa: PTH118
            for place in level
            for entry in sorted(os.scandir(self.tree / place), key=lambda e: e.name)
            if entry.is_dir(follow_symlinks=False)
        ]

    def _copy_file(self, top: int, path: str) -> None:
        place, _, name = path.rpartition("/")
        target = self.tree / path
        with _reading(top, place) as here:
            try:
                source = os.open(name, _FILE, dir_fd=here)
            except FileNotFoundError:
                target.unlink()
                return
            with open(source, "rb") as file, target.open("wb") as copy:  # noqa: PTH123
                mode = os.fstat(source).st_mode
                if not stat.S_ISREG(mode):
                    msg = "a file changed into something else while it was read"
                    raise BadFilesError(msg)
                while chunk := file.read(_CHUNK):
                    self._bytes += len(chunk)
                    if self._bytes > self.limits.total_bytes:
                        msg = f"more than {self.limits.total_bytes} bytes cannot be submitted"
                        raise BadFilesError(msg)
                    copy.write(chunk)
        target.chmod(0o755 if mode & stat.S_IXUSR else 0o644)


@contextlib.contextmanager
def _reading(top: int, place: str) -> Iterator[int]:
    """The directory at ``place`` below ``top``, never through a link."""
    here = os.dup(top)
    try:
        for name in Path(place).parts:
            here = _step(here, name)
        yield here
    except OSError as err:
        if err.errno in _OURS:
            raise
        # Its name can be anything, so it is not repeated.
        msg = "a directory or file cannot be read, or changed into something else"
        raise BadFilesError(msg) from err
    finally:
        os.close(here)
