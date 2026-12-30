"""The tools of a job whose agent somebody else runs, and the copy of its files."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from http.server import BaseHTTPRequestHandler
from typing import TYPE_CHECKING

import pytest
from test_job_tools import Setup

from syn_recipe.evals import sockets, trees
from syn_recipe.evals.sandbox import python
from syn_recipe.evals.trees import BadFilesError, GitError, check_out, commit_tree, git
from syn_recipe.jobs import broker, live, snapshot
from syn_recipe.jobs.live import Live, copy_history, opened
from syn_recipe.jobs.registry import NotSettledError
from syn_recipe.jobs.run import checked_out
from syn_recipe.jobs.snapshot import Copy, Limits, Shared, start_from
from syn_recipe.loader import load_recipe

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

pytestmark = pytest.mark.unit

URL = "https://github.com/octo/repo"
SECRET = "only the platform may read this"


class Platform:
    """A project checked out in a directory that an agent shares, and our own places."""

    def __init__(self, root: Path) -> None:
        self.operator = Setup(root)
        self.shared, self.ours = root / "shared", root / "ours"
        self.project = self.shared / "repos/repo"
        self.project.parent.mkdir(parents=True)
        self.ours.mkdir()
        origin = self.operator.clone
        (origin / ".gitignore").write_text("target/\n*.log\n")
        git("add", "-A", cwd=origin)
        git("commit", "-q", "-m", "rules", cwd=origin)
        subprocess.run(["git", "clone", "-q", origin, self.project], check=True)
        (self.ours / "secret").write_text(SECRET)
        self.clone = self.ours / "clone"
        self.base = copy_history(self.project, URL, self.clone)
        self.files = Shared(self.shared, "repos/repo")

    def live(self) -> Live:
        return Live(
            recipe=load_recipe(self.operator.recipe),
            agent="main",
            registry=self.operator.registry,
            job="exec-1-build",
            repo="octo/repo",
            clone=self.clone,
            base=self.base,
            files=self.files,
            client=self.shared / ".tools",
            client_python=python(),
            out=self.ours / "job",
        )

    @contextmanager
    def copied(self) -> Iterator[Copy]:
        with checked_out(self.clone, self.ours) as checkout:
            start = start_from(checkout, self.base)
        with self.files.copied(self.clone, start, self.ours) as copy:
            yield copy

    def started_again(self) -> None:
        """What the project has now is the base."""
        git("add", "-A", cwd=self.project)
        git("commit", "-q", "-m", "more", cwd=self.project)
        self.clone = self.ours / "clone-2"
        self.base = copy_history(self.project, URL, self.clone)

    def same_as_git(self, sha: str) -> bool:
        """Whether a plain ``git add -A`` of the agent gives the same."""
        git("add", "-A", cwd=self.project)
        mine = git("write-tree", cwd=self.project)
        return git("rev-parse", f"{sha}^{{tree}}", cwd=self.clone) == mine

    def commit(self) -> str:
        with self.copied() as copy:
            return commit_tree(self.clone, self.base, copy.files)

    def in_commit(self, sha: str) -> dict[str, str]:
        names = git("ls-tree", "-r", "-z", "--name-only", sha, cwd=self.clone).split("\0")
        return {n: git("show", f"{sha}:{n}", cwd=self.clone) for n in names if n}


@pytest.fixture
def platform(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Platform:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    return Platform(tmp_path)


def _tool(client: Path, *asks: str) -> tuple[int, dict[str, object]]:
    done = subprocess.run([client, *asks], capture_output=True, text=True, check=False)
    return done.returncode, json.loads(done.stdout)


def test_the_agent_builds_what_it_has_not_committed(platform: Platform) -> None:
    with opened(platform.live()) as job:
        assert _tool(job.client, "builder", "test", "package=core")[0] == 1
        (platform.project / "value.txt").write_text("good\n")
        assert _tool(job.client, "builder", "test", "package=core")[0] == 0
    assert job.done["passed"] == ["builder test core"]
    assert platform.in_commit(str(job.done["commit"]))["value.txt"] == "good"
    assert json.loads((platform.ours / "job/job.json").read_text()) == job.done
    calls = (platform.ours / "job/calls.jsonl").read_text().splitlines()
    assert [json.loads(line)["outcome"] for line in calls] == ["fail", "pass"]
    # Nothing of the project is kept twice, and its own repository is as it was.
    assert not [p for p in (platform.ours / "job").iterdir() if p.name.startswith("files-")]
    assert git("rev-parse", "HEAD", cwd=platform.project) == platform.base


def test_a_commit_of_the_agent_changes_nothing_about_the_base(platform: Platform) -> None:
    (platform.project / "value.txt").write_text("good\n")
    git("commit", "-q", "-a", "-m", "mine", cwd=platform.project)
    with opened(platform.live()) as job:
        assert _tool(job.client, "builder", "test", "package=core")[0] == 0
    parent = git("rev-parse", f"{job.done['commit']}^", cwd=platform.clone)
    assert (parent, job.done["base"]) == (platform.base, platform.base)


def test_a_later_edit_is_not_proven(platform: Platform) -> None:
    (platform.project / "value.txt").write_text("good\n")
    with opened(platform.live()) as job:
        _tool(job.client, "builder", "test", "package=core")
        (platform.project / "more").write_text("x")
    assert job.done["passed"] == []


def test_a_job_that_does_not_fit_the_registry_is_not_opened(platform: Platform) -> None:
    platform.operator.register("example.other")
    with pytest.raises(NotSettledError), opened(platform.live()):
        pass
    assert not (platform.shared / ".tools").exists()


def test_a_client_directory_that_the_project_made_is_refused(platform: Platform) -> None:
    (platform.shared / ".tools").symlink_to(platform.ours)
    with pytest.raises(FileExistsError), opened(platform.live()):
        pass
    assert not (platform.ours / "tool").exists()


def test_the_end_of_a_job_removes_no_socket_of_another(platform: Platform) -> None:
    other = platform.ours / "other"
    other.mkdir()
    (other / "tool.sock").write_text("another job's")
    with opened(platform.live()):
        (platform.shared / ".tools").rename(platform.shared / "moved")
        (platform.shared / ".tools").symlink_to(other)
    assert (other / "tool.sock").exists()


@pytest.mark.parametrize("step", ["start_from", "_desk", "install", "listen"])
def test_a_client_directory_that_is_replaced_meanwhile_leads_nowhere(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    other = platform.ours / "other"
    other.mkdir()
    (other / "tool").write_text("ours")
    (other / "tool").chmod(0o600)
    where = {"install": (broker, "install_client"), "listen": (sockets, "listen")}
    module, name = where.get(step, (live, step))
    real = getattr(module, name)

    def replaced(*args: object, **kwargs: object) -> object:
        (platform.shared / ".tools").rename(platform.shared / "moved")
        (platform.shared / ".tools").symlink_to(other)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, replaced)
    # Either it notices, or it goes on in the directory that it made.
    with contextlib.suppress(OSError), opened(platform.live()):
        pass
    assert [path.name for path in other.iterdir()] == ["tool"]
    assert ((other / "tool").read_text(), (other / "tool").stat().st_mode & 0o777) == (
        "ours",
        0o600,
    )


def test_a_socket_that_became_a_link_changes_nothing_where_it_leads(tmp_path: Path) -> None:
    (tmp_path / "secret").touch(0o600)
    real = socketserver.UnixStreamServer.server_bind

    class Replaced(sockets.Server):
        def server_bind(self) -> None:
            real(self)
            (tmp_path / "s").unlink()
            (tmp_path / "s").symlink_to("secret")

    with pytest.MonkeyPatch.context() as patch, sockets.holding(tmp_path) as here:
        patch.setattr(sockets, "Server", Replaced)
        with contextlib.suppress(OSError):
            sockets.listen(here, "s", BaseHTTPRequestHandler, mode=0o666).server_close()
    assert (tmp_path / "secret").stat().st_mode & 0o777 == 0o600


def test_a_new_rule_also_changes_the_form_of_a_file_in_the_next_build(platform: Platform) -> None:
    (platform.project / "value.txt").write_text("good\n")
    with opened(platform.live()) as job:
        assert _tool(job.client, "builder", "test", "package=core")[0] == 0
        rules = "value.txt working-tree-encoding=UTF-16LE\n"
        (platform.project / ".gitattributes").write_text(rules)
        (platform.project / "value.txt").write_bytes("good\n".encode("utf-16-le"))
        # The same content for git, but not what this builder looks for.
        assert _tool(job.client, "builder", "test", "package=core")[0] == 1


def test_a_build_after_another_keeps_the_files_that_are_the_same(platform: Platform) -> None:
    with checked_out(platform.clone, platform.ours) as checkout:
        (platform.project / "new").write_text("x")
        first = platform.commit()
        (platform.project / ".gitattributes").write_text("*.none text\n")
        second = platform.commit()
        check_out(platform.base, checkout)
        os.utime(checkout / "value.txt", (1_600_000_000, 1_600_000_000))
        git("update-index", "-q", "--refresh", cwd=checkout)
        check_out(first, checkout)
        assert (checkout / "value.txt").stat().st_mtime == 1_600_000_000
        check_out(second, checkout)
        check_out(platform.base, checkout)
        assert {path.name for path in checkout.iterdir()} == {".git", ".gitignore", "value.txt"}


def test_a_caller_that_fails_still_gets_a_record(platform: Platform) -> None:
    (platform.project / "value.txt").write_text("good\n")

    def fail() -> None:
        with opened(platform.live()) as job:
            assert _tool(job.client, "builder", "test", "package=core")[0] == 0
            msg = "the container is gone"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="the container is gone"):
        fail()
    done = json.loads((platform.ours / "job/job.json").read_text())
    assert done["passed"] == ["builder test core"]


def test_who_waits_when_the_job_ends_is_not_copied_for(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    copying, go_on, copies = threading.Event(), threading.Event(), list[int]()
    real = Shared.copied

    def slow(self: Shared, clone: Path, base: str, place: Path) -> object:
        copies.append(1)
        copying.set()
        go_on.wait(20)
        return real(self, clone, base, place)

    monkeypatch.setattr(Shared, "copied", slow)
    with ThreadPoolExecutor() as pool:
        with opened(platform.live()) as job:
            asks = [
                pool.submit(_tool, job.client, "builder", "test", "package=core") for _ in range(4)
            ]
            assert copying.wait(20)
            # Long enough for the others to be in line.
            time.sleep(2)
            threading.Timer(1, go_on.set).start()
        codes = [ask.result()[0] for ask in asks]
    # One for the agent and one for the end, and nothing was built after the end.
    assert (len(copies), codes.count(0), codes.count(1)) == (2, 0, 0)


@pytest.mark.parametrize(
    ("limits", "small", "big"),
    [
        (
            Limits(entries=100, name_bytes=9_000, total_bytes=100_000, job_bytes=1_500_000),
            *(80, 90_000),
        ),
        # The directory and the commit are as large as the files here.
        (Limits(entries=5, name_bytes=100, total_bytes=100, job_bytes=62_000), 1, 20),
    ],
)
def test_there_is_an_end_to_what_a_job_stores(
    platform: Platform, limits: Limits, small: int, big: int
) -> None:
    platform.files = replace(platform.files, limits=limits)
    before = live._stored(platform.clone)
    with opened(platform.live()) as job:
        for _ in range(3):
            # Git needs a whole block for each of the small ones.
            for n in range(small):
                (platform.project / f"small-{n}").write_bytes(os.urandom(4))
            (platform.project / "big").write_bytes(os.urandom(big))
            code, said = _tool(job.client, "builder", "test", "package=core")
        assert code == 2
        assert "may not store more than" in str(said["detail"])
        (platform.project / "big").write_bytes(os.urandom(big))
    assert live._stored(platform.clone) - before <= limits.job_bytes
    # The last files are still recorded.
    names = git("ls-tree", "-r", "--name-only", str(job.done["commit"]), cwd=platform.clone)
    assert "big" in names.splitlines()


# --- the copy -----------------------------------------------------------------


def test_the_copy_is_what_a_commit_would_hold(platform: Platform) -> None:
    project = platform.project
    (project / "new/deep").mkdir(parents=True)
    (project / "new/deep/run.sh").write_text("run")
    (project / "new/deep/run.sh").chmod(0o755)
    (project / "target/debug").mkdir(parents=True)
    (project / "target/debug/big").write_text("x")
    (project / "new/trace.log").write_text("x")
    (project / "value.txt").unlink()
    with platform.copied() as copy:
        sha = commit_tree(platform.clone, platform.base, copy.files)
        assert copy.left_out == ["target", "new/trace.log"]
        assert not (copy.tree / "target").exists()
    assert set(platform.in_commit(sha)) == {".gitignore", "new/deep/run.sh"}
    assert git("ls-tree", sha, "new/deep/run.sh", cwd=platform.clone).startswith("100755")


def test_nothing_changed_is_the_same_tree(platform: Platform) -> None:
    same = git("rev-parse", f"{platform.commit()}^{{tree}}", cwd=platform.clone)
    assert same == git("rev-parse", f"{platform.base}^{{tree}}", cwd=platform.clone)


def test_an_ignored_file_that_the_project_has_is_copied(platform: Platform) -> None:
    origin = platform.operator.clone
    (origin / "target").mkdir()
    (origin / "target/kept").write_text("old")
    git("add", "-f", "target/kept", cwd=origin)
    git("commit", "-q", "-m", "kept", cwd=origin)
    git("pull", "-q", cwd=platform.project)
    platform.clone = platform.ours / "clone-2"
    platform.base = copy_history(platform.project, URL, platform.clone)
    (platform.project / "target/kept").write_text("new")
    (platform.project / "target/other").write_text("x")
    files = platform.in_commit(platform.commit())
    assert files["target/kept"] == "new"
    assert "target/other" not in files


def test_a_link_is_a_link_and_never_what_it_leads_to(platform: Platform) -> None:
    (platform.project / "leak").symlink_to(platform.ours / "secret")
    with platform.copied() as copy:
        assert (copy.tree / "leak").is_symlink()
    with pytest.raises(BadFilesError, match="symlink"):
        platform.commit()


@pytest.mark.parametrize("inside", ["repos", "repos/repo"])
def test_a_link_above_the_files_is_not_followed(platform: Platform, inside: str) -> None:
    where = platform.shared / inside
    where.rename(platform.shared / "moved")
    where.symlink_to(platform.ours)
    with pytest.raises(BadFilesError, match="gone or closed"):
        platform.commit()


def _swap(monkeypatch: pytest.MonkeyPatch, method: str, act: Callable[[], None]) -> None:
    """Do ``act`` just before the copy goes on with ``method``, as an agent could."""
    real = getattr(Copy, method)
    todo = [act]

    def swapped(self: Copy, *args: object) -> object:
        if todo:
            todo.pop()()
        return real(self, *args)

    monkeypatch.setattr(Copy, method, swapped)


@pytest.mark.parametrize("method", ["_ignored", "_copy_file"])
def test_a_directory_that_becomes_a_link_shows_nothing(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    place = platform.project / "docs"
    place.mkdir()
    (place / "secret").write_text("harmless")

    def act() -> None:
        place.rename(platform.shared / "moved")
        place.symlink_to(platform.ours)

    _swap(monkeypatch, method, act)
    with pytest.raises(BadFilesError, match="changed into something else"):
        platform.commit()


def test_a_file_that_becomes_a_link_shows_nothing(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = platform.project / "value.txt"

    def act() -> None:
        file.unlink()
        file.symlink_to(platform.ours / "secret")

    _swap(monkeypatch, "_ignored", act)
    with pytest.raises(BadFilesError, match="changed into something else"):
        platform.commit()


def test_a_pipe_holds_nobody_up(platform: Platform, monkeypatch: pytest.MonkeyPatch) -> None:
    os.mkfifo(platform.project / "pipe")
    assert "pipe" not in platform.in_commit(platform.commit())
    file = platform.project / "value.txt"

    def act() -> None:
        file.unlink()
        os.mkfifo(file)

    _swap(monkeypatch, "_ignored", act)
    with pytest.raises(BadFilesError, match="something else"):
        platform.commit()


def test_a_file_that_goes_away_meanwhile_is_deleted(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    _swap(monkeypatch, "_ignored", (platform.project / "value.txt").unlink)
    assert set(platform.in_commit(platform.commit())) == {".gitignore"}


def test_the_settings_of_the_agents_repository_run_nothing(platform: Platform) -> None:
    ran = platform.shared / "ran"
    git("config", "filter.x.clean", f"touch {ran}; cat", cwd=platform.project)
    git("config", "core.fsmonitor", f"touch {ran}", cwd=platform.project)
    (platform.project / ".gitattributes").write_text("* filter=x\n")
    (platform.project / "value.txt").write_text("good\n")
    assert platform.in_commit(platform.commit())["value.txt"] == "good"
    assert not ran.exists()


@pytest.mark.parametrize("kind", ["directory", "file"])
def test_a_repository_inside_is_refused(platform: Platform, kind: str) -> None:
    inner = platform.project / "inner"
    inner.mkdir()
    if kind == "directory":
        git("init", "-q", cwd=inner)
    else:
        (inner / ".git").write_text(f"gitdir: {platform.ours}")
    with pytest.raises(BadFilesError, match="repository of its own"):
        platform.commit()


def test_a_repository_in_a_place_that_is_left_out_harms_nobody(platform: Platform) -> None:
    """As the evals submit: from the files where they are, without the hidden tests."""
    inner = platform.project / "inner"
    inner.mkdir()
    git("init", "-q", cwd=inner)
    (inner / "file").write_text("x")
    git("add", "-A", cwd=inner)
    git("commit", "-q", "-m", "inner", cwd=inner)
    with pytest.raises(BadFilesError, match="repository of its own"):
        commit_tree(platform.clone, platform.base, platform.project)
    sha = commit_tree(platform.clone, platform.base, platform.project, leave_out=("inner",))
    assert "inner" not in platform.in_commit(sha)


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
@pytest.mark.parametrize("name", ["closed", "value.txt"])
def test_what_cannot_be_read_is_not_left_out_in_silence(platform: Platform, name: str) -> None:
    path = platform.project / name
    path.mkdir(exist_ok=True) if name == "closed" else None
    path.chmod(0)
    try:
        with pytest.raises(BadFilesError, match="cannot be read"):
            platform.commit()
    finally:
        path.chmod(0o755)


@pytest.mark.parametrize(
    ("limits", "says"),
    [
        (Limits(entries=3), "more than 3 files"),
        (Limits(total_bytes=3), "more than 3 bytes"),
        (Limits(depth=2), "more than 2 deep"),
        (Limits(name_bytes=20), "names of more than 20 bytes"),
        (Limits(total_bytes=30), "more than 30 bytes"),
        (Limits(rule_bytes=3), "files of more than 3 bytes"),
        (Limits(rules_s=0), "in reasonable time"),
        (Limits(checkout_bytes=4 * 100), "more than 400 bytes in a checkout"),
    ],
)
def test_there_is_an_end_to_how_much_is_copied(
    platform: Platform, limits: Limits, says: str
) -> None:
    (platform.project / "a/b/c").mkdir(parents=True)
    (platform.project / "a/b/c/d").write_text("x")
    (platform.project / "a/link").symlink_to("x" * 40)
    # Git can put the name of the file's object into each of these.
    (platform.project / "a/names").write_text("$Id$" * 2)
    platform.files = replace(platform.files, limits=limits)
    with pytest.raises(BadFilesError, match=says):
        platform.commit()


def test_the_deepest_directory_that_is_allowed_can_be_submitted(platform: Platform) -> None:
    (platform.project / "a/b").mkdir(parents=True)
    (platform.project / "a/b/c").write_text("x")
    platform.files = replace(platform.files, limits=Limits(depth=2))
    assert "a/b/c" in platform.in_commit(platform.commit())


def test_rules_that_are_ignored_themselves_still_count(platform: Platform) -> None:
    # Many tools leave a directory like this one.
    cache = platform.project / "cache"
    (cache / "v/deep").mkdir(parents=True)
    (cache / ".gitignore").write_text("*\n")
    (cache / "v/deep/data").write_text("x")
    src = platform.project / "src"
    (src / "more").mkdir(parents=True)
    (src / ".gitignore").write_text(".gitignore\n*.tmp\n!keep.log\n")
    for name in ("a.tmp", "keep.log", "more/b.tmp", "more/keep.log", "more/main"):
        (src / name).write_text("x")
    with platform.copied() as copy:
        sha = commit_tree(platform.clone, platform.base, copy.files)
        assert copy.left_out == [
            *("cache/.gitignore", "cache/v", "src/.gitignore", "src/a.tmp"),
            "src/more/b.tmp",
        ]
    new = {n for n in platform.in_commit(sha) if n.startswith(("cache", "src"))}
    assert new == {"src/keep.log", "src/more/keep.log", "src/more/main"}


def test_attributes_that_are_ignored_still_count(platform: Platform) -> None:
    (platform.project / ".gitignore").write_text(".gitattributes\n")
    (platform.project / ".gitattributes").write_text("*.txt text eol=lf\n")
    (platform.project / "new.txt").write_bytes(b"a\r\nb\r\n")
    sha = platform.commit()
    assert set(platform.in_commit(sha)) == {".gitignore", "value.txt", "new.txt"}
    # "a", "b" and two line ends, as a plain `git add` would store it.
    assert git("cat-file", "-s", f"{sha}:new.txt", cwd=platform.clone) == "4"


def test_attributes_that_git_cannot_convert_harm_nobody_if_they_are_ignored(
    platform: Platform,
) -> None:
    (platform.project / ".gitignore").write_text(".gitattributes\n")
    (platform.project / ".gitattributes").write_text(
        ".gitattributes working-tree-encoding=UTF-16\n"
    )
    (platform.project / "new").write_text("x")
    assert set(platform.in_commit(platform.commit())) == {".gitignore", "value.txt", "new"}


def test_a_new_rule_changes_only_the_files_that_the_agent_changed(platform: Platform) -> None:
    for name in ("old.txt", "edited.txt"):
        (platform.project / name).write_bytes(b"a\r\n")
        # Git reads a file again that is as new as its index, and would then convert it.
        os.utime(platform.project / name, (1_600_000_000, 1_600_000_000))
    platform.started_again()
    (platform.project / ".gitattributes").write_text("*.txt text eol=lf\n")
    (platform.project / "edited.txt").write_bytes(b"ab\r\n")
    sha = platform.commit()
    sizes = [
        git("cat-file", "-s", f"{sha}:{name}", cwd=platform.clone)
        for name in ("old.txt", "edited.txt")
    ]
    assert sizes == ["3", "3"]
    assert platform.same_as_git(sha)


def test_a_file_that_git_checks_out_in_another_form_is_compared_in_that_form(
    platform: Platform,
) -> None:
    rules = "*.txt text eol=crlf\n*.wide working-tree-encoding=UTF-16LE\n"
    (platform.project / ".gitattributes").write_text(rules)
    (platform.project / "old.txt").write_bytes(b"a\r\n")
    (platform.project / "a.wide").write_bytes("AB".encode("utf-16-le"))
    os.utime(platform.project / "old.txt", (1_600_000_000, 1_600_000_000))
    platform.started_again()
    # The bytes that git stores for "AB", which are one other letter in this encoding.
    (platform.project / "a.wide").write_bytes(b"AB")
    sha = platform.commit()
    assert platform.in_commit(sha)["a.wide"] == b"AB".decode("utf-16-le")
    assert platform.same_as_git(sha)
    git("checkout", "-q", "--", "a.wide", cwd=platform.project)
    (platform.project / ".gitattributes").unlink()
    sha = platform.commit()
    # Two characters, as in the base: nobody touched it.
    assert git("cat-file", "-s", f"{sha}:old.txt", cwd=platform.clone) == "2"


def test_what_became_something_else_is_committed_so(platform: Platform) -> None:
    for name in ("file", "gone", "tool"):
        (platform.project / name).write_text("x")
    (platform.project / "place").mkdir()
    (platform.project / "place/inside").write_text("x")
    platform.started_again()
    (platform.project / "gone").unlink()
    (platform.project / "tool").chmod(0o755)
    (platform.project / "file").unlink()
    (platform.project / "file").mkdir()
    (platform.project / "file/inside").write_text("y")
    (platform.project / "place/inside").unlink()
    (platform.project / "place").rmdir()
    (platform.project / "place").write_text("z")
    sha = platform.commit()
    assert platform.same_as_git(sha)
    assert {"file/inside", "place", "tool"} < set(platform.in_commit(sha))


def test_an_ignored_file_where_a_directory_was_is_left_out_as_git_does(platform: Platform) -> None:
    (platform.project / "place").mkdir()
    (platform.project / "place/inside").write_text("x")
    platform.started_again()
    (platform.project / "place/inside").unlink()
    (platform.project / "place").rmdir()
    (platform.project / "place").write_text("y")
    (platform.project / ".gitignore").write_text("/place\n")
    with platform.copied() as copy:
        assert platform.same_as_git(commit_tree(platform.clone, platform.base, copy.files))
        assert copy.left_out == ["place"]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16-le", "utf-16-be", "utf-32-le"])
def test_names_of_objects_count_in_every_encoding(platform: Platform, encoding: str) -> None:
    (platform.project / "names").write_bytes(("$Id$" * 100).encode(encoding))
    platform.files = replace(platform.files, limits=Limits(checkout_bytes=4 * 100 * 71))
    with pytest.raises(BadFilesError, match="in a checkout"):
        platform.commit()


@pytest.mark.parametrize("before", range(1, 5))
def test_the_name_of_an_object_counts_where_two_reads_meet(platform: Platform, before: int) -> None:
    text = b"x" * (1024**2 - before) + b"$Id$"
    (platform.project / "names").write_bytes(text)
    most = 4 * (len(text) + 1 + 70)
    platform.files = replace(platform.files, limits=Limits(checkout_bytes=most))
    with pytest.raises(BadFilesError, match="in a checkout"):
        platform.commit()


@pytest.mark.parametrize("at_once", [1, 2, 7, 64 * 1024])
def test_the_rule_of_the_last_file_counts_wherever_a_read_ends(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, at_once: int
) -> None:
    for number in range(7):
        (platform.project / f"{number}.x").touch()
    rules = "*.x working-tree-encoding=UTF-8\n"
    (platform.project / ".gitattributes").write_text(rules)
    monkeypatch.setattr(trees, "_AT_ONCE", at_once)
    platform.commit()
    (platform.project / ".gitattributes").write_text(f"{rules}6.x working-tree-encoding=UTF-7\n")
    with pytest.raises(BadFilesError, match="working-tree-encoding"):
        platform.commit()


def test_a_rule_as_long_as_git_reads_is_refused(platform: Platform) -> None:
    for number in range(300):
        (platform.project / f"{number}.x").touch()
    rule = f"* working-tree-encoding={'x' * 1900}\n"
    (platform.project / ".gitattributes").write_text(rule)
    with pytest.raises(BadFilesError, match="working-tree-encoding"):
        platform.commit()


class Endless(io.RawIOBase):
    """Git, with a value that does not end."""

    def __init__(self) -> None:
        self.start = b"a.x\0working-tree-encoding\0"
        self.given = 0

    def read(self, size: int = -1, /) -> bytes:
        self.given += size
        some, self.start = self.start, b""
        return some.ljust(size, b"x")


def test_of_a_long_value_only_the_start_is_read() -> None:
    said = Endless()
    (value,) = trees._values(said)
    assert set(value) == {ord("x")}
    assert said.given == trees._AT_ONCE


def other_check_attr(monkeypatch: pytest.MonkeyPatch, place: Path, code: str) -> None:
    """Git, but `check-attr` is this Python program."""
    place.mkdir()
    program = place / "git"
    real = shutil.which("git")
    program.write_text(
        f"#!{sys.executable} -I\nimport os, sys, time\n"
        f"if 'check-attr' not in sys.argv: os.execv({real!r}, ['git', *sys.argv[1:]])\n{code}\n"
    )
    program.chmod(0o755)
    monkeypatch.setenv("PATH", f"{place}{os.pathsep}{os.environ['PATH']}")


# A git without a limit for the length of a rule, and any number of files.
REPEATS = (
    "while True: sys.stdout.write('a.x\\0working-tree-encoding\\0' + 'x' * 100 * 1024 + '\\0')"
)


def test_git_is_stopped_at_the_first_long_value(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (platform.project / "a.x").touch()
    other_check_attr(monkeypatch, tmp_path / "bin", REPEATS)
    with pytest.raises(BadFilesError, match="names a working-tree-encoding"):
        platform.commit()


def test_a_git_that_does_not_say_every_encoding_is_no_yes(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (platform.project / "a.x").touch()
    other_check_attr(monkeypatch, tmp_path / "bin", "sys.exit(1)")
    with pytest.raises(GitError, match="did not answer for 1 files") as caught:
        platform.commit()
    assert not isinstance(caught.value, BadFilesError)


def test_a_git_that_never_answers_is_stopped(
    platform: Platform, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (platform.project / "a.x").touch()
    other_check_attr(monkeypatch, tmp_path / "bin", "time.sleep(600)")
    paths, env = ("a.x",), {"GIT_DIR": git("rev-parse", "--absolute-git-dir", cwd=platform.clone)}
    monkeypatch.setattr(trees, "_ADD_LIMIT_S", 1)
    with pytest.raises(BadFilesError, match="within 1 s"):
        trees._refuse_encodings(platform.project, env, paths)


@pytest.mark.parametrize("name", ["IBM037", "UTF-7", "ebcdic-us", "CP930", "cp1250x"])
def test_an_encoding_that_we_cannot_count_in_is_refused(platform: Platform, name: str) -> None:
    (platform.project / ".gitattributes").write_text(f"*.x ident working-tree-encoding={name}\n")
    (platform.project / "a.x").write_text("x")
    with pytest.raises(BadFilesError, match="working-tree-encoding"):
        platform.commit()


def test_a_name_that_only_looks_like_a_comment_has_its_encoding(platform: Platform) -> None:
    (platform.project / ".gitattributes").write_text("\v#a working-tree-encoding=CP930\n")
    (platform.project / "\v#a").write_text("x")
    with pytest.raises(BadFilesError, match="working-tree-encoding"):
        platform.commit()


def test_an_ignored_rule_does_not_hide_the_encoding_that_a_checkout_uses(
    platform: Platform,
) -> None:
    (platform.project / "place").mkdir()
    (platform.project / "place/a.x").write_text("x")
    (platform.project / ".gitattributes").write_text("*.x working-tree-encoding=UTF-7\n")
    (platform.project / ".gitignore").write_text("/place/.gitattributes\n")
    (platform.project / "place/.gitattributes").write_text("*.x working-tree-encoding=UTF-8\n")
    with pytest.raises(BadFilesError, match="working-tree-encoding"):
        platform.commit()


def test_a_rule_that_git_can_only_read_once_it_is_stored_counts(platform: Platform) -> None:
    (platform.project / "place").mkdir()
    (platform.project / "place/a.x").write_text("x")
    rules = "place/.gitattributes working-tree-encoding=UTF-16LE\n"
    (platform.project / ".gitattributes").write_text(rules)
    hidden = "*.x working-tree-encoding=UTF-7\n".encode("utf-16-le")
    (platform.project / "place/.gitattributes").write_bytes(hidden)
    with pytest.raises(BadFilesError, match="working-tree-encoding"):
        platform.commit()


def test_an_encoding_that_is_known_or_that_no_file_has_is_fine(platform: Platform) -> None:
    rules = (
        " # once working-tree-encoding=UTF-7\n*.a working-tree-encoding=Shift_JIS\n"
        "*.a custom=working-tree-encoding=UTF-7\n*.b working-tree-encoding=UTF-7\n"
    )
    (platform.project / ".gitattributes").write_text(rules)
    (platform.project / "new.a").write_bytes("\u3042".encode("shift_jis"))
    assert platform.in_commit(platform.commit())["new.a"] == "\u3042"


def test_what_names_the_encoding_of_a_file_counts_in_a_checkout(platform: Platform) -> None:
    for number in range(100):
        (platform.project / f"{number}.txt").write_text("x")
    platform.started_again()
    (platform.project / ".gitattributes").write_text("*.txt working-tree-encoding=UTF-32\n")
    # Four bytes for the letter, and four that say how it is written.
    platform.files = replace(platform.files, limits=Limits(checkout_bytes=100 * 8 - 1))
    with pytest.raises(BadFilesError, match="in a checkout"):
        platform.commit()


def test_a_job_that_could_not_store_its_end_is_not_possible() -> None:
    with pytest.raises(ValueError, match="room for two copies"):
        Limits(job_bytes=1024**2)


def test_a_submodule_stays_at_the_commit_of_the_base(platform: Platform) -> None:
    lib = platform.operator.clone.parent / "lib"
    lib.mkdir()
    git("init", "-q", cwd=lib)
    (lib / "file").write_text("x")
    git("add", "-A", cwd=lib)
    git("commit", "-q", "-m", "lib", cwd=lib)
    how = (
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "--quiet",
        "add",
        str(lib),
        "vendor/lib",
    )
    git(*how, cwd=platform.project)
    git("commit", "-q", "-m", "submodule", cwd=platform.project)
    platform.clone = platform.ours / "clone-2"
    platform.base = copy_history(platform.project, URL, platform.clone)
    (platform.project / "vendor/lib/file").write_text("changed")
    (platform.project / "a.log").write_text("x")
    with platform.copied() as copy:
        sha = commit_tree(platform.clone, platform.base, copy.files)
        # First, although the other one was found sooner.
        assert copy.left_out == ["vendor/lib", "a.log"]
    trees = [git("rev-parse", f"{c}^{{tree}}", cwd=platform.clone) for c in (sha, platform.base)]
    assert trees[0] == trees[1]
    # Not a submodule any more, so it is a file of the project like any other.
    shutil.rmtree(platform.project / "vendor/lib")
    (platform.project / "vendor/lib").write_text("a file")
    with (platform.project / ".gitignore").open("a") as rules:
        rules.write("vendor/lib\n")
    assert platform.in_commit(platform.commit())["vendor/lib"] == "a file"


def test_a_strange_name_is_only_a_name(platform: Platform) -> None:
    names = {":(top)x", "*", "-f", "a\nb", "!c", "#d", " e ", "\\f", 'g"h'}
    for name in names:
        (platform.project / name).write_text("x")
    (platform.project / "i\nj.log").write_text("x")
    listed = git("ls-tree", "-r", "-z", "--name-only", platform.commit(), cwd=platform.clone)
    assert {*listed.split("\0")} - {"", ".gitignore", "value.txt"} == names


def test_a_name_that_comes_twice_writes_through_no_link(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A directory that changes while it is read can list one so."""
    real = Copy._list

    def twice(self: Copy, top: int, place: str) -> list[tuple[str, snapshot._Kind]]:
        (self.tree / "value.txt").symlink_to(platform.ours / "secret")
        return real(self, top, place)

    monkeypatch.setattr(Copy, "_list", twice)
    with pytest.raises(BadFilesError):
        platform.commit()
    assert (platform.ours / "secret").read_text() == SECRET


def test_what_is_ignored_does_not_count(platform: Platform) -> None:
    (platform.project / "target").mkdir()
    for n in range(50):
        (platform.project / f"target/{n}").write_text("x")
    platform.files = replace(platform.files, limits=Limits(entries=10))
    platform.commit()


def test_a_full_disk_is_not_the_agents_fault(
    platform: Platform, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(self: Copy, top: int, path: str) -> None:
        with snapshot._reading(top, ""):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(Copy, "_copy_file", full)
    with pytest.raises(OSError, match="No space left") as caught:
        platform.commit()
    assert not isinstance(caught.value, GitError)


# --- our own clone --------------------------------------------------------------


def test_a_checkout_with_a_part_of_the_history_is_enough(platform: Platform) -> None:
    source = f"file://{platform.operator.clone}"
    part = platform.shared / "repos/part"
    subprocess.run(["git", "clone", "-q", "--depth", "1", source, part], check=True)
    platform.clone = platform.ours / "clone-2"
    platform.base = copy_history(part, URL, platform.clone)
    platform.files = Shared(platform.shared, "repos/part")
    assert git("rev-list", "--count", platform.base, cwd=platform.clone) == "1"
    with opened(platform.live()) as job:
        (part / "value.txt").write_text("good\n")
        assert _tool(job.client, "builder", "test", "package=core")[0] == 0
    assert job.done["tree"]


def test_our_clone_has_the_history_and_the_projects_name(platform: Platform) -> None:
    clone = platform.clone
    assert git("remote", "get-url", "origin", cwd=clone) == URL
    remote = git("rev-parse", "refs/remotes/origin/HEAD", cwd=platform.project)
    assert git("rev-list", "--count", remote, cwd=clone) == "2"
    assert git("for-each-ref", "--format=%(refname)", "refs/remotes", cwd=clone)
    # On its own: the agent can remove what it likes.
    assert "alternate" not in git("count-objects", "-v", cwd=clone)
