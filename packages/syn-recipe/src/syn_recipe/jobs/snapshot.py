"""Copy an agent's files while the agent may still be changing them.

The agent shares a directory with us, but it sees only that directory and we see much more. If git
read the files where they are, the agent could put a link in the place of a directory at the right
moment. Git would then read our files, and the agent could build them and look. So every directory
and file is opened from the one above it, never through a link, and git sees only the copy.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import os
import re
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.trees import BadFilesError, Exact, git

if TYPE_CHECKING:
    from collections.abc import Iterator

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# Without O_NONBLOCK a pipe would hold us until somebody writes to it.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# Never over something that is there, and never through a link.
_NEW_FILE = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
_CHUNK = 1024 * 1024
# Git keeps every line of these in memory, at many times its length.
_RULES = (".gitignore", ".gitattributes")
# What the smallest object of git takes on a disk, with its header.
_OBJECT = 4096 + 128
# How long a file can get when git writes it: a letter in an encoding of four bytes, and `$Id$`
# with the name of an object of 64 letters in it.
_WIDEST, _LONGEST_ID = 4, 71
# As plain text, and in the encodings that have empty bytes between the letters.
_ID = re.compile(rb"\$\0{0,3}I\0{0,3}d")
_ENCODING = re.compile(rb"working-tree-encoding=(\S+)", re.IGNORECASE)
# All others here write plain letters as ASCII does, so _ID finds them. Named one by one, because
# the number next to one of these can be an EBCDIC.
_KNOWN_ENCODINGS = re.compile(
    rb"UTF-?8|UTF-?(16|32)([BL]E)?(-BOM)?|(US-)?ASCII|ISO-?8859-\d{1,2}|LATIN-?1"
    rb"|(WINDOWS-|CP)125\d|CP(932|936|949|950)|SHIFT[_-]JIS|SJIS|EUC-(JP|KR|CN|TW)"
    rb"|GBK|GB2312|GB18030|BIG5(-HKSCS)?|KOI8-[RU]",
    re.IGNORECASE,
)
# These say something about our own machine, not about the agent's files.
_OURS = (errno.ENOSPC, errno.EDQUOT, errno.EMFILE, errno.ENFILE, errno.EIO, errno.ENOMEM)


@dataclass(frozen=True)
class Limits:
    """What git ignores does not count, except for its name."""

    entries: int = 200_000
    # All paths together, because git repeats them.
    name_bytes: int = 50 * 1024**2
    total_bytes: int = 2 * 1024**3
    rule_bytes: int = 4 * 1024**2
    depth: int = 100
    # For git to apply all .gitignore files. A pattern can be written to take forever.
    rules_s: float = 120
    # What the builds of one job may add to our clone, all together. A build needs room for the
    # most that it and the end of the job can store.
    job_bytes: int = 10 * 1024**3
    # What a build's checkout may take, at the worst that a .gitattributes can make of these files.
    checkout_bytes: int = 10 * 1024**3

    def __post_init__(self) -> None:
        # Otherwise the end of a job, which nobody can refuse, would store more than it may.
        if self.job_bytes < 2 * self.most_stored:
            msg = f"a job needs room for two copies, which is {2 * self.most_stored} bytes"
            raise ValueError(msg)

    @property
    def most_stored(self) -> int:
        """For one copy. Git may store a file in another encoding, which can be half as long again."""
        # Two more objects: the directory at the top, and the commit.
        return self.total_bytes * 3 // 2 + (self.entries + 2) * _OBJECT + self.name_bytes


@dataclass(frozen=True)
class Start:
    """What the agent began with. Git can store a file in another form than it checks it out."""

    commit: str
    # Of each file: whether it is a program, and the digest of its bytes in a checkout.
    files: dict[str, tuple[bool, str]]


def start_from(checkout: Path, commit: str) -> Start:
    """``checkout`` is one of ours, that no agent can reach."""
    git("checkout", "-q", "--force", "--detach", commit, cwd=checkout)
    files: dict[str, tuple[bool, str]] = {}
    for entry in git("ls-tree", "-r", "-z", commit, cwd=checkout).split("\0"):
        about, _, name = entry.partition("\t")
        if about.startswith("100"):
            with (checkout / name).open("rb") as file:
                is_program = bool(os.fstat(file.fileno()).st_mode & stat.S_IXUSR)
                files[name] = (is_program, hashlib.file_digest(file, "sha256").hexdigest())
    return Start(commit, files)


@dataclass(frozen=True)
class Shared:
    """An agent's project at ``inside``, in the directory ``root`` that the agent can write to."""

    root: Path
    inside: str
    limits: Limits = field(default_factory=Limits)

    @contextlib.contextmanager
    def copied(self, clone: Path, start: Start, place: Path) -> Iterator[Copy]:
        """Its files as they are now, without what a ``.gitignore`` keeps out of a commit."""
        with tempfile.TemporaryDirectory(prefix="files-", dir=place) as tmp:
            copy = Copy(Path(tmp, "tree"), self.limits, start)
            copy.tree.mkdir()
            env = {
                "GIT_DIR": git("rev-parse", "--absolute-git-dir", cwd=clone),
                "GIT_INDEX_FILE": str(Path(tmp, "index")),
                "GIT_WORK_TREE": str(copy.tree),
            }
            git("read-tree", start.commit, cwd=clone, env=env)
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


class _Kind(Enum):
    DIRECTORY = auto()
    LINK = auto()
    FILE = auto()


def _kind(entry: os.DirEntry[str]) -> _Kind | None:
    """Git has no way to store anything else, such as a socket or a pipe."""
    if entry.is_symlink():
        return _Kind.LINK
    if entry.is_dir(follow_symlinks=False):
        return _Kind.DIRECTORY
    return _Kind.FILE if entry.is_file(follow_symlinks=False) else None


@dataclass
class Copy:
    """Exactly what is to be committed, so git may not apply the ``.gitignore`` files again."""

    tree: Path
    limits: Limits
    start: Start
    # What no commit has, for people to read: what a .gitignore names, and the files of a
    # submodule. A whole directory is one entry.
    left_out: list[str] = field(default_factory=list)
    # All paths of the base, except for directories.
    _base: set[str] = field(default_factory=set)
    # The directories that they are in.
    _above: set[str] = field(default_factory=set)
    _submodules: set[str] = field(default_factory=set)
    # The files and links to commit. True if the base has exactly the same.
    _taken: dict[str, bool] = field(default_factory=dict)
    _copied: dict[str, bool] = field(default_factory=dict)
    # Submodules that are still directories.
    _kept: set[str] = field(default_factory=set)
    _entries: int = 0
    _name_bytes: int = 0
    _bytes: int = 0
    _checkout_bytes: int = 0
    _rule_bytes: int = 0
    _rules_s: float = 0

    def fill(self, top: int, env: dict[str, str]) -> None:
        """One level of directories after the other, so that nothing in an ignored one is read."""
        self._look_at_the_base(env)
        level = [""]
        for _ in range(self.limits.depth + 1):
            found = [item for place in level for item in self._list(top, place)]
            ignored = self._ignored(found, env)
            for path, kind in found:
                (self._leave_out if path in ignored else self._take)(top, path, kind)
            level = self._further_down(found, ignored)
            if not level:
                return
        msg = f"directories more than {self.limits.depth} deep cannot be submitted"
        raise BadFilesError(msg)

    def _further_down(self, found: list[tuple[str, _Kind]], ignored: set[str]) -> list[str]:
        closed = ignored | self._kept
        return [path for path, kind in found if kind is _Kind.DIRECTORY and path not in closed]

    @property
    def files(self) -> Exact:
        """What nobody changed keeps the base's version, also where a .gitattributes asks for
        another one. A plain ``git add`` does so too, as long as it believes its index."""
        changed = tuple(path for path, is_same in self._taken.items() if not is_same)
        return Exact(self.tree, changed, tuple(self._base - self._taken.keys() - self._kept))

    def _look_at_the_base(self, env: dict[str, str]) -> None:
        for entry in git("ls-files", "--stage", "-z", cwd=self.tree, env=env).split("\0"):
            about, _, name = entry.partition("\t")
            if name:
                self._base.add(name)
                self._above.update(str(place) for place in Path(name).parents)
                if about.startswith("160000 "):
                    self._submodules.add(name)

    def _is_new(self, path: str, kind: _Kind) -> bool:
        is_above = kind is _Kind.DIRECTORY and path in self._above
        return not is_above and path not in self._base

    @staticmethod
    def _has_files(top: int, place: str) -> bool:
        with _reading(top, place) as here, os.scandir(here) as entries:
            return next(entries, None) is not None

    def _leave_out(self, top: int, path: str, kind: _Kind) -> None:
        self.left_out.append(path)
        if kind is _Kind.DIRECTORY:
            (self.tree / path).rmdir()
        elif kind is _Kind.FILE and Path(path).name == ".gitattributes":
            # Git goes by it for other files, whether or not it is a part of the project.
            self._copy_file(top, path)

    def _take(self, top: int, path: str, kind: _Kind) -> None:
        if kind is _Kind.LINK:
            self._copy_link(top, path)
        elif kind is _Kind.FILE:
            if Path(path).name != ".gitignore":
                self._copy_file(top, path)
            if path in self._copied:
                self._taken[path] = self._copied[path]
        elif path in self._submodules:
            # Git stores only the name of a submodule's commit. An empty directory keeps that of
            # the base, and the agent's own repository in there is never asked.
            self._kept.add(path)
            if self._has_files(top, path):
                # Before all others, because a long list is not shown to its end.
                self.left_out.insert(0, path)

    def _list(self, top: int, place: str) -> list[tuple[str, _Kind]]:
        """What is in ``place``. Git needs its directories and its rules in the copy to judge it."""
        kinds: dict[str, _Kind] = {}
        with _reading(top, place) as here, os.scandir(here) as entries:
            # A name can come twice while the directory changes.
            for entry in entries:
                path = os.path.join(place, entry.name)  # noqa: PTH118
                self._count_name(path)
                if entry.name == ".git":
                    self._skip_repository(place)
                elif kind := _kind(entry):
                    kinds[path] = kind
            for path, kind in kinds.items():
                if kind is _Kind.DIRECTORY:
                    (self.tree / path).mkdir()
        rules = os.path.join(place, ".gitignore")  # noqa: PTH118
        if kinds.get(rules) is _Kind.FILE:
            self._copy_file(top, rules)
        return sorted(kinds.items(), key=lambda item: item[0])

    def _count_name(self, path: str) -> None:
        self._entries += 1
        self._name_bytes += len(os.fsencode(path))
        if self._entries > self.limits.entries:
            msg = f"more than {self.limits.entries} files cannot be submitted"
            raise BadFilesError(msg)
        if self._name_bytes > self.limits.name_bytes:
            msg = f"names of more than {self.limits.name_bytes} bytes cannot be submitted"
            raise BadFilesError(msg)

    @staticmethod
    def _skip_repository(place: str) -> None:
        """The project's own history is not submitted. One further down would hide its files."""
        if place:
            msg = f"{place} is a repository of its own, whose files would not be submitted"
            raise BadFilesError(msg)

    def _ignored(self, found: list[tuple[str, _Kind]], env: dict[str, str]) -> set[str]:
        """Which of these git keeps out. A .gitignore says nothing about what the base has."""
        paths = [path for path, kind in found if self._is_new(path, kind)]
        if not paths:
            return set()
        started = time.monotonic()
        try:
            said = git(
                *("check-ignore", "--no-index", "--stdin", "-z"),
                cwd=self.tree,
                # It knows no literal paths. After ./ nothing in a name is special either.
                env=env | {"GIT_LITERAL_PATHSPECS": "0"},
                limit_s=max(0.0, self.limits.rules_s - self._rules_s),
                told="\0".join(f"./{path}" for path in paths),
                # 1 if it ignores none of them.
                fine=(0, 1),
            )
        except subprocess.TimeoutExpired as err:
            msg = "git cannot apply the .gitignore files in reasonable time"
            raise BadFilesError(msg) from err
        self._rules_s += time.monotonic() - started
        return {name.removeprefix("./") for name in said.split("\0") if name}

    def _copy_link(self, top: int, path: str) -> None:
        place, _, name = path.rpartition("/")
        with _reading(top, place) as here, contextlib.suppress(FileNotFoundError):
            target = os.readlink(name, dir_fd=here)
            self._count_bytes(len(os.fsencode(target)), is_rule=False)
            (self.tree / path).symlink_to(target)
            self._taken[path] = False

    def _copy_file(self, top: int, path: str) -> None:
        place, _, name = path.rpartition("/")
        with _reading(top, place) as here:
            try:
                source = os.open(name, _FILE, dir_fd=here)
            except FileNotFoundError:
                # Removed in the meantime.
                return
            with open(source, "rb") as file:  # noqa: PTH123
                about = os.fstat(source)
                if not stat.S_ISREG(about.st_mode):
                    msg = "a file changed into something else while it was read"
                    raise BadFilesError(msg)
                is_program = bool(about.st_mode & stat.S_IXUSR)
                digest = hashlib.sha256()
                target = os.open(self.tree / path, _NEW_FILE, 0o600)
                with open(target, "wb") as copy:  # noqa: PTH123
                    while chunk := file.read(_CHUNK):
                        self._count_bytes(len(chunk), is_rule=name in _RULES)
                        self._count_checkout(chunk)
                        copy.write(chunk)
                        digest.update(chunk)
                    os.fchmod(target, 0o755 if is_program else 0o644)
                now = (is_program, digest.hexdigest())
                self._copied[path] = now == self.start.files.get(path)
        if name == ".gitattributes":
            self._check_encodings((self.tree / path).read_bytes())

    @staticmethod
    def _check_encodings(rules: bytes) -> None:
        """In one that we do not know, nobody could say how long a checkout gets."""
        # Git skips a line that begins with #, also after blanks.
        lines = [line for line in rules.split(b"\n") if not line.lstrip().startswith(b"#")]
        named = [name for line in lines for name in _ENCODING.findall(line)]
        if not all(map(_KNOWN_ENCODINGS.fullmatch, named)):
            msg = "a .gitattributes names a working-tree-encoding that cannot be submitted"
            raise BadFilesError(msg)

    def _count_checkout(self, chunk: bytes) -> None:
        # A line can get one more character at its end.
        longest = len(chunk) + chunk.count(b"\n") + _LONGEST_ID * len(_ID.findall(chunk))
        self._checkout_bytes += _WIDEST * longest
        if self._checkout_bytes > self.limits.checkout_bytes:
            msg = f"files that may take more than {self.limits.checkout_bytes} bytes in a checkout"
            raise BadFilesError(f"{msg} cannot be submitted")

    def _count_bytes(self, more: int, *, is_rule: bool) -> None:
        self._bytes += more
        self._rule_bytes += more if is_rule else 0
        if self._bytes > self.limits.total_bytes:
            msg = f"more than {self.limits.total_bytes} bytes cannot be submitted"
            raise BadFilesError(msg)
        if self._rule_bytes > self.limits.rule_bytes:
            msg = f"{' and '.join(_RULES)} files of more than {self.limits.rule_bytes} bytes"
            raise BadFilesError(f"{msg} cannot be submitted")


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
