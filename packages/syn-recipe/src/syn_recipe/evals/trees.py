"""Move source trees between the runner's real clone and the agent's workspace.

The agent gets one commit with no history, because the fix it is asked for is in the
history. The runner turns the agent's files back into a commit on the real base, in its
own clone, so a build service can build exactly that.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator


class GitError(RuntimeError):
    pass


class BadFilesError(GitError):
    """The agent left files that cannot be submitted. That is its result, not a fault here."""


class NewLinkError(BadFilesError):
    """A symlink the agent made. A build could follow it to the answer or out of the tree."""


# The runner's own git settings must not change what the agent is graded on.
_ENV = {
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_LITERAL_PATHSPECS": "1",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "GIT_AUTHOR_NAME": "eval",
    "GIT_AUTHOR_EMAIL": "eval@example.invalid",
    "GIT_COMMITTER_NAME": "eval",
    "GIT_COMMITTER_EMAIL": "eval@example.invalid",
    # Fixed, so the same tree on the same base is always the same commit.
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
}


# A checkout holds the agent's files, and a hook could be one of them.
_OUR_SETTINGS = (
    *("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false"),
    # A commit would start a cleanup that goes on while the runner moves or deletes the files.
    *("-c", "gc.auto=0", "-c", "maintenance.auto=false"),
    # The clone's own settings must not decide which of the agent's files count, or change them.
    *("-c", "core.excludesFile=/dev/null", "-c", "core.attributesFile=/dev/null"),
    *("-c", "core.autocrlf=false", "-c", "core.sparseCheckout=false"),
)


# For all files of a project. Minutes on a large one, on a busy machine.
_ADD_LIMIT_S = 900
# What is read of an answer at once, and more than the name of any encoding has.
_AT_ONCE = 64 * 1024
_LONGEST_ENCODING = 64
# Inside the project. Linux allows 4096 for all of it.
_LONGEST_PATH = 2000
# In these, plain letters are as in ASCII, some with empty bytes between them, and no character
# takes more than four bytes. So jobs/snapshot.py can say how long a checkout may get. Named one by
# one, because the number next to one of these can be an EBCDIC.
_KNOWN_ENCODINGS = re.compile(
    r"UTF-?8|UTF-?(16|32)([BL]E)?(-BOM)?|(US-)?ASCII|ISO-?8859-\d{1,2}|LATIN-?1"
    r"|(WINDOWS-|CP)125\d|CP(932|936|949|950)|SHIFT[_-]JIS|SJIS|EUC-(JP|KR|CN|TW)"
    r"|GBK|GB2312|GB18030|BIG5(-HKSCS)?|KOI8-[RU]",
    re.IGNORECASE | re.ASCII,
)
# What a plain `git clone` sets, and settings about talking to a server. Any other could run a
# program or change what a submission holds.
_HARMLESS = (
    *("remote.", "branch.", "user.", "credential.", "http.", "gc.", "extensions."),
    *("core.repositoryformatversion", "core.bare", "core.logallrefupdates"),
)
_AS_CLONED = {"core.filemode": "true", "core.symlinks": "true"}
# macOS needs these for its file system.
_ON_A_MAC = {"core.ignorecase": "true", "core.precomposeunicode": "true"}


def _is_harmless(name: str, value: str) -> bool:
    expected = _AS_CLONED | (_ON_A_MAC if sys.platform == "darwin" else {})
    return name.startswith(_HARMLESS) or expected.get(name) == value


def printable(text: str) -> str:
    """Spell out what is not UTF-8 or only half a character: no stored file can hold it."""

    def spell(half: re.Match[str]) -> str:
        code = ord(half[0])
        return f"\\x{code - 0xDC00:02x}" if 0xDC80 <= code <= 0xDCFF else f"\\u{code:04x}"

    return re.sub("[\ud800-\udfff]", spell, text)


def check_path() -> None:
    """Refuse a relative directory in PATH, also an empty one, which means the current one.

    The runner starts programs inside the agent's files, and would find the agent's there.
    """
    if not all(Path(place).is_absolute() for place in os.environ.get("PATH", "").split(os.pathsep)):
        msg = "PATH has a relative or empty entry, so a file of the agent could be started as git"
        raise GitError(msg)


def _environment(env: dict[str, str] | None) -> dict[str, str]:
    check_path()
    # Without the caller's GIT_*: one can name another repository, index or template.
    inherited = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**inherited, **_ENV, **(env or {})}


def git(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None = None,
    limit_s: float | None = None,
    told: str = "",
    fine: tuple[int, ...] = (0,),
) -> str:
    return _git(*args, cwd=cwd, env=env, limit_s=limit_s, told=told, fine=fine)[0]


def _git(
    *args: str,
    cwd: Path,
    env: dict[str, str] | None,
    limit_s: float | None,
    told: str = "",
    fine: tuple[int, ...] = (0,),
) -> tuple[str, str]:
    """What git said, and what it complained about although it succeeded.

    ``told`` is its input, and ``fine`` are the exit codes that are no failure.
    """
    done = subprocess.run(
        ["git", *_OUR_SETTINGS, *args],
        cwd=cwd,
        env=_environment(env),
        input=told.encode("utf-8", "surrogateescape"),
        capture_output=True,
        check=False,
        timeout=limit_s,
    )
    # The name of a file need not be UTF-8, and can hold any line break. So no text mode, which
    # would change one, and no strip().
    said, problem = (text.decode("utf-8", "surrogateescape") for text in (done.stdout, done.stderr))
    if done.returncode not in fine:
        msg = printable(f"git {' '.join(args)}: {problem.strip()}")
        raise GitError(msg)
    return said.removesuffix("\n"), problem


def git_at_most(
    limit: int, *args: str, cwd: Path, env: dict[str, str] | None = None
) -> bytes | None:
    """What git said, or None if that is more than ``limit`` bytes. The rest is never read."""
    command = ["git", *_OUR_SETTINGS, *args]
    with (
        tempfile.TemporaryFile() as problem,
        subprocess.Popen(
            command, cwd=cwd, env=_environment(env), stdout=subprocess.PIPE, stderr=problem
        ) as process,
    ):
        said = process.stdout.read(limit + 1) if process.stdout else b""
        if len(said) > limit:
            process.kill()
            return None
        if process.wait() != 0:
            problem.seek(0)
            why = problem.read().decode("utf-8", "surrogateescape").strip()
            msg = printable(f"git {' '.join(args)}: {why}")
            raise GitError(msg)
    return said


def check_clone(clone: Path) -> None:
    """Refuse a clone whose settings run programs, or that borrows from a repository elsewhere.

    The build tool may use git too, without our settings. And nobody hides the other
    repository's files from the agent.
    """
    # Not `--git-path objects`: git would follow the link and not tell.
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=clone))
    _check_history(clone, common)
    for private in (common / "info" / name for name in ("exclude", "attributes")):
        lines = private.read_text().splitlines() if private.exists() else []
        if any(line.strip() and not line.startswith("#") for line in lines):
            msg = f"{private} has rules that the agent does not see; use a fresh clone"
            raise GitError(msg)
    _check_settings(clone)


def _check_history(clone: Path, common: Path) -> None:
    if "alternate: " in git("count-objects", "-v", cwd=clone):
        msg = f"{clone} shares its objects with another repository; use a full clone"
        raise GitError(msg)
    objects = common / "objects"
    if links := [p for p in (objects, *objects.rglob("*")) if p.is_symlink()]:
        msg = f"{links[0]} is a link, so part of the history is elsewhere; use a full clone"
        raise GitError(msg)
    grafts = Path(git("rev-parse", "--git-path", "info/grafts", cwd=clone))
    if git("for-each-ref", "refs/replace", cwd=clone) or (clone / grafts).exists():
        msg = f"{clone} replaces commits by others, so a sha does not say what is in it"
        raise GitError(msg)


def _check_settings(clone: Path) -> None:
    said = git("config", "--list", "--show-scope", "--includes", "-z", cwd=clone).split("\0")
    for scope, setting in zip(said[::2], said[1::2], strict=False):
        name, _, value = setting.partition("\n")
        if scope != "command" and not _is_harmless(name.lower(), value):
            msg = (
                f"{clone} sets {name}. That could run the agent's files or change what it "
                "submits; use a fresh clone"
            )
            raise GitError(msg)


def write_whole(path: Path, text: str) -> None:
    # A name of its own, so that no other file is ever written over.
    draft = path.with_name(f".{path.name}.{secrets.token_hex(8)}.draft")
    with draft.open("x") as file:
        file.write(text)
    draft.replace(path)


def repository_dirs(clone: Path) -> tuple[Path, ...]:
    """Every directory with the clone's history, or with files from it: any may hold the fix."""
    own = (
        git("rev-parse", "--path-format=absolute", which, cwd=clone)
        for which in ("--git-dir", "--git-common-dir")
    )
    trees = (
        line.removeprefix("worktree ")
        for line in git("worktree", "list", "--porcelain", "-z", cwd=clone).split("\0")
        if line.startswith("worktree ")
    )
    return tuple(sorted({Path(line).resolve() for line in (*own, *trees)}))


def _refuse_new_links(clone: Path, base: str, env: dict[str, str]) -> None:
    # -z: without it, git spells some names differently.
    how = ("--cached", "--raw", "-z", "--no-renames")
    said = git("diff-index", *how, base, cwd=clone, env=env).split("\0")
    for about, path in zip(said[::2], said[1::2], strict=False):
        if about.split()[1] == "120000":
            msg = f"{path} is a new or changed symlink, which a submission may not have"
            raise NewLinkError(msg)


def _has_files(directory: Path) -> bool:
    try:
        return any(directory.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        # Nobody can say what is in there.
        return True


def _refuse_repositories(source: Path, clone: Path, env: dict[str, str]) -> None:
    """Of a repository inside the project, git submits a commit's name and none of the files."""
    for entry in git("ls-files", "--stage", "-z", cwd=clone, env=env).split("\0"):
        about, _, path = entry.partition("\t")
        # The project's own submodules are empty directories here.
        if about.startswith("160000 ") and _has_files(source / path):
            msg = f"{path} is a repository of its own, whose files would not be submitted"
            raise BadFilesError(msg)


def _refuse_long_paths(clone: Path, base: str, env: dict[str, str]) -> None:
    """The grader's own directories have longer names than the agent's, so it may not fit there."""
    how = ("--cached", "-z", "--name-only", "--no-renames", "--diff-filter=A")
    for path in git("diff-index", *how, base, cwd=clone, env=env).split("\0"):
        if len(os.fsencode(path)) > _LONGEST_PATH:
            # Not a part of the name: a secret that is cut in two is not recognised any more.
            msg = f"a new file has a path of more than {_LONGEST_PATH} bytes"
            raise BadFilesError(msg)


def _write_files(clone: Path, commit: str, workspace: Path) -> Path:
    # Git runs in the clone, so a relative path would mean a place in there.
    workspace = workspace.resolve()
    workspace.mkdir(parents=True)
    with tempfile.TemporaryDirectory() as tmp:
        env = {
            "GIT_DIR": git("rev-parse", "--absolute-git-dir", cwd=clone),
            "GIT_INDEX_FILE": str(Path(tmp, "index")),
            # Not the clone's own files: git would follow the .gitattributes it finds there.
            "GIT_WORK_TREE": str(workspace),
        }
        git("read-tree", commit, cwd=workspace, env=env)
        git("checkout-index", "-a", cwd=workspace, env=env)
    return workspace


def export_base(clone: Path, base: str, workspace: Path) -> None:
    """Write ``base`` to ``workspace`` as a fresh one-commit repository."""
    workspace = _write_files(clone, base, workspace)
    # No template: git would copy its files into what the agent gets.
    git("init", "-q", "--template=", cwd=workspace)
    # -f: a file the project both tracks and ignores is part of base.
    git("add", "-A", "-f", ".", cwd=workspace)
    git("commit", "-q", "--no-verify", "--allow-empty", "-m", "base", cwd=workspace)


def export_submission(clone: Path, base: str, commit: str, workspace: Path) -> None:
    """Write ``commit``'s files as uncommitted work on ``base``: what the agent could have left."""
    # Never staged: the agent's .gitattributes can make git fail on a test that grading added.
    _write_files(clone, commit, workspace)
    restore_git(clone, base, workspace)


def try_to_remove(root: Path) -> None:
    """A directory that an agent wrote in, which can have closed it. What it links to stays as it is."""
    with contextlib.suppress(OSError, RecursionError):
        root.chmod(0o755)
        for place, names, _ in os.walk(root):
            for path in (Path(place, name) for name in names):
                if not path.is_symlink():
                    path.chmod(0o755)
    with contextlib.suppress(OSError, RecursionError):
        shutil.rmtree(root, ignore_errors=True)


def restore_git(clone: Path, base: str, workspace: Path) -> None:
    """Replace the agent's repository data with a fresh one, and leave its files alone.

    Git runs commands named in a repository's own config, and somebody may look at the
    workspace later.
    """
    theirs = workspace / ".git"
    # The agent may have taken away the rights that moving it needs.
    workspace.chmod(0o755)
    # A link first: following one can fail.
    if not theirs.is_symlink() and theirs.is_dir():
        theirs.chmod(0o755)
    if os.path.lexists(theirs):
        # In one step, whatever is in there. Its paths can be too long to remove, and that may
        # not cost a session that is over and paid for.
        aside = Path(tempfile.mkdtemp(prefix="left-", dir=workspace.parent))
        theirs.rename(aside / "git")
        # What cannot be removed is in nobody's way.
        try_to_remove(aside)
    with tempfile.TemporaryDirectory() as tmp:
        fresh = Path(tmp, "fresh")
        export_base(clone, base, fresh)
        shutil.move(fresh / ".git", theirs)


def _refuse_new_files_under(path: str, clone: Path, base: str, env: dict[str, str]) -> None:
    """Putting a file at ``path`` would silently remove them, and a failing test with them."""
    there = git("ls-files", "-z", "--", path, cwd=clone, env=env).split("\0")
    before = git("ls-tree", "-r", "-z", "--name-only", base, "--", path, cwd=clone).split("\0")
    if new := sorted(p for p in {*there} - {*before} if p.startswith(f"{path}/")):
        msg = f"{path} has to be a file, but the submission has {new[0]}"
        raise BadFilesError(msg)


def _take(path: str, take_from: str, clone: Path, base: str, env: dict[str, str]) -> None:
    """Put the version at ``take_from`` into the index."""
    entry = git("ls-tree", take_from, "--", path, cwd=clone)
    if not entry and git("ls-tree", base, "--", path, cwd=clone):
        # The fix deletes this test, so it is deleted here too. Only that file: the agent
        # may have made a directory of it, with tests of its own.
        git("update-index", "--force-remove", "--", path, cwd=clone, env=env)
        return
    if not entry:
        msg = f"{path} exists neither at {base} nor at {take_from}"
        raise GitError(msg)
    _refuse_new_files_under(path, clone, base, env)
    mode, _, blob = entry.split()[:3]
    # --replace: a file of the agent can be where this path needs a directory.
    how = ("--add", "--replace", "--cacheinfo", f"{mode},{blob},{path}")
    git("update-index", *how, cwd=clone, env=env)


@contextlib.contextmanager
def _agents_files(source: Path) -> Iterator[None]:
    """Git works on files that an agent made and may still be changing."""
    try:
        yield
    except subprocess.TimeoutExpired as err:
        # Git waits forever for a pipe that has the name of one of its own files.
        msg = f"git could not read these files within {_ADD_LIMIT_S} s"
        raise BadFilesError(msg) from err
    except OSError as err:
        # The error names what could not be used. Looking now could show another state.
        if str(err.filename) != str(source):
            raise
        msg = "the directory of these files is gone or closed"
        raise BadFilesError(msg) from err


def _read_files(*args: str, source: Path, env: dict[str, str], told: str = "") -> str:
    # In English, because the next lines look for some words of it.
    plain = env | {"LC_ALL": "C"}
    with _agents_files(source):
        said, problem = _git(*args, cwd=source, env=plain, limit_s=_ADD_LIMIT_S, told=told)
    if "could not open directory" in problem:
        # To git that is only a warning, and it goes on without the files in there.
        msg = "git cannot look into every directory of these files"
        raise BadFilesError(msg)
    return said


def ignored_files(clone: Path, commit: str, source: Path) -> list[str]:
    """What a ``.gitignore`` kept out of ``commit``. Never through ``source``'s own repository."""
    git_dir = git("rev-parse", "--absolute-git-dir", cwd=clone)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_DIR": git_dir, "GIT_INDEX_FILE": str(Path(tmp, "index"))}
        git("read-tree", commit, cwd=clone, env=env)
        env["GIT_WORK_TREE"] = str(source)
        how = ("--others", "--ignored", "--exclude-standard", "--directory", "-z")
        found = _read_files("ls-files", *how, source=source, env=env)
    return [name for name in found.split("\0") if name]


@dataclass(frozen=True)
class Exact:
    """What differs from the base, already decided. Git is not asked what to commit.

    It still reads the ``.gitattributes`` in ``tree``, whether or not they are committed.
    """

    tree: Path
    changed: tuple[str, ...]
    gone: tuple[str, ...]


def _add(source: Path | Exact, env: dict[str, str]) -> None:
    if not isinstance(source, Exact):
        _read_files("add", "-A", ".", source=source, env=env)
        return
    # First what is gone: a directory may be where a file was.
    _update(source.tree, env, source.gone, "--force-remove")
    _refuse_encodings(source.tree, env, source.changed)
    _update(source.tree, env, source.changed, "--add", "--replace")


def _update(tree: Path, env: dict[str, str], paths: tuple[str, ...], *how: str) -> None:
    if paths:
        how = ("update-index", *how, "-z", "--stdin")
        _read_files(*how, source=tree, env=env, told="\0".join(paths))


def _refuse_encodings(tree: Path, env: dict[str, str], paths: tuple[str, ...], *how: str) -> None:
    """Of an encoding that we do not know, nobody could say how long a checkout gets."""
    how = ("check-attr", *how, "-z", "--stdin", "working-tree-encoding")
    open_paths = sum(map(bool, paths))
    with _agents_files(tree), _answer(*how, cwd=tree, env=env, told=paths) as said:
        for value in _values(said):
            if value not in (b"unspecified", b"") and not _is_known(value):
                msg = "a .gitattributes names a working-tree-encoding that cannot be submitted"
                raise BadFilesError(msg)
            open_paths -= 1
    if open_paths:
        msg = f"git {' '.join(how)}: it did not answer for {open_paths} files"
        raise GitError(msg)


def _is_known(encoding: bytes) -> bool:
    return bool(_KNOWN_ENCODINGS.fullmatch(encoding.decode("ascii", "replace")))


@contextlib.contextmanager
def _answer(
    *args: str, cwd: Path, env: dict[str, str], told: tuple[str, ...]
) -> Iterator[IO[bytes]]:
    """What git says while it says it. It is stopped as soon as nobody wants to know more."""
    with tempfile.TemporaryFile() as asked:
        # From a file, so git never waits for us to write while we wait for it.
        asked.writelines(path.encode("utf-8", "surrogateescape") + b"\0" for path in told if path)
        asked.seek(0)
        command = ["git", *_OUR_SETTINGS, *args]
        with subprocess.Popen(
            command,
            cwd=cwd,
            env=_environment(env),
            stdin=asked,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        ) as running:
            end = time.monotonic() + _ADD_LIMIT_S
            timer = threading.Timer(_ADD_LIMIT_S, running.kill)
            timer.start()
            try:
                assert running.stdout is not None
                yield running.stdout
            finally:
                timer.cancel()
                running.kill()
            if time.monotonic() >= end:
                raise subprocess.TimeoutExpired(command, _ADD_LIMIT_S)


def _values(said: IO[bytes]) -> Iterator[bytes]:
    """The third of every path, attribute and value.

    An agent can write a value of any length, and git repeats it for every file. So only the start
    of one that is too long for an encoding is ever kept, and it is the last.
    """
    rest, place = b"", 0
    while some := said.read(_AT_ONCE):
        *whole, rest = (rest + some).split(b"\0")
        yield from whole[(2 - place) % 3 :: 3]
        place = (place + len(whole)) % 3
        if place == 2 and len(rest) > _LONGEST_ENCODING:
            yield rest
            return


def _refuse_encodings_in_a_checkout(source: Path | Exact | None, env: dict[str, str]) -> None:
    """That goes by the rules in the commit, and not all of the agent's are in there."""
    if isinstance(source, Exact):
        paths = tuple(git("ls-files", "-z", cwd=source.tree, env=env).split("\0"))
        _refuse_encodings(source.tree, env, paths, "--cached")


def check_out(commit: str, checkout: Path) -> None:
    """Every file as a new checkout of ``commit`` has it. Git leaves one alone that has the same
    content in both commits, also if a .gitattributes now asks for another form of it."""
    before = git("rev-parse", "HEAD", cwd=checkout)
    how = ("checkout", "-q", "--force", "--detach", commit)
    git(*how, cwd=checkout)
    changed = git("diff-tree", "-r", "-z", "--name-only", before, commit, cwd=checkout)
    if any(Path(name).name == ".gitattributes" for name in changed.split("\0")):
        # Not every time: a new file would tell the build that it has to start over.
        git("read-tree", "--empty", cwd=checkout)
        git(*how, cwd=checkout)


def commit_tree(
    clone: Path,
    base: str,
    source: Path | Exact | None = None,
    *,
    leave_out: tuple[str, ...] = (),
    take_from: str | None = None,
    take: tuple[str, ...] = (),
) -> str:
    """Commit a tree on top of ``base`` in ``clone`` and return its sha.

    The tree is ``source``'s files (or ``base`` itself), without ``leave_out``, and with
    every path in ``take`` replaced by its version at ``take_from``.
    """
    git_dir = git("rev-parse", "--absolute-git-dir", cwd=clone)
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_DIR": git_dir, "GIT_INDEX_FILE": str(Path(tmp, "index"))}
        git("read-tree", base, cwd=clone, env=env)
        if source is not None:
            env["GIT_WORK_TREE"] = str(source.tree if isinstance(source, Exact) else source)
            _add(source, env)
        for path in leave_out:
            git("rm", "-qrf", "--cached", "--ignore-unmatch", "--", path, cwd=clone, env=env)
        if source is not None:
            _refuse_repositories(Path(env["GIT_WORK_TREE"]), clone, env)
        _refuse_new_links(clone, base, env)
        _refuse_long_paths(clone, base, env)
        for path in take if take_from else ():
            _take(path, str(take_from), clone, base, env)
        _refuse_encodings_in_a_checkout(source, env)
        written = git("write-tree", cwd=clone, env=env)
    return git("commit-tree", written, "-p", base, "-m", "eval submission", cwd=clone)


def commit_patch(clone: Path, base: str, patch: str) -> str:
    """Commit ``base`` with a patch from the pack, without touching any file of ``clone``."""
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp, "patch")
        file.write_text(patch)
        env = {
            "GIT_DIR": git("rev-parse", "--absolute-git-dir", cwd=clone),
            "GIT_INDEX_FILE": str(Path(tmp, "index")),
        }
        git("read-tree", base, cwd=clone, env=env)
        git("apply", "--cached", str(file), cwd=clone, env=env)
        tree = git("write-tree", cwd=clone, env=env)
    return git("commit-tree", tree, "-p", base, "-m", "eval control", cwd=clone)
