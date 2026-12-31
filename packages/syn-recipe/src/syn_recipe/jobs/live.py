"""Serve the tools of a job whose agent somebody else runs, in files that both of us see.

``run`` starts a command itself. A platform that starts its agents in containers of its own uses
this instead: it opens the job when the project is checked out and before the agent starts, and
closes it when the agent has ended.
"""

from __future__ import annotations

import contextlib
import os
import threading
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import RequestRefusedError, Submission
from syn_recipe.evals.sockets import holding
from syn_recipe.evals.trees import (
    BadFilesError,
    check_clone,
    commit_tree,
    git,
    printable,
)
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import settle
from syn_recipe.jobs.run import MOST_NAMED, builders_for, check_python, checked_out
from syn_recipe.jobs.snapshot import Start, start_from
from syn_recipe.jobs.steps import Step, conclude, noting
from syn_recipe.jobs.visual import Brief, Ending, look, ready, shows_only

if TYPE_CHECKING:
    from collections.abc import Iterator

    from syn_recipe.evals.trees import Exact
    from syn_recipe.jobs.registry import Grant
    from syn_recipe.jobs.snapshot import Shared
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.runtime.hook_dispatch import JsonObject


@dataclass(frozen=True)
class Live:
    """``clone`` and ``out`` are ours alone. The agent sees neither."""

    recipe: RecipeExtensions
    agent: str
    registry: Path
    # The caller's name for this job, and part of the name of a ref.
    job: str
    repo: str
    clone: Path
    base: str
    files: Shared
    # A new directory for the client and its socket, where the agent sees it but outside its files.
    client: Path
    client_python: str
    # Must not exist yet. It holds the record.
    out: Path
    # For a recipe with a visual check.
    brief: Brief = field(default_factory=Brief)


@dataclass
class Open:
    """A job that is being served."""

    client: Path
    # What came of it, once it is closed.
    done: JsonObject = field(default_factory=dict)


def copy_history(checkout: Path, url: str, clone: Path) -> str:
    """Take the history of a fresh checkout to a clone of our own, and return its commit.

    Before the agent starts: afterwards nothing in ``checkout`` can be trusted. ``url`` becomes the
    clone's origin, because a build tool may look there for the project's name.
    """
    clone.mkdir(mode=0o700, parents=True)
    git("init", "-q", "--template=", cwd=clone)
    ours = "refs/heads/base"
    wanted = (f"HEAD:{ours}", "refs/remotes/origin/*:refs/remotes/origin/*")
    how = ("-q", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules")
    # A checkout may have only a part of the history, and then so does the clone.
    how += ("--update-shallow",)
    git("fetch", *how, str(checkout.resolve()), *wanted, cwd=clone)
    git("remote", "add", "origin", url, cwd=clone)
    base = git("rev-parse", ours, cwd=clone)
    git("update-ref", "--no-deref", "HEAD", base, cwd=clone)
    return base


@contextlib.contextmanager
def opened(live: Live) -> Iterator[Open]:
    """Answer the agent until the block ends, and then say what passed for its last files."""
    # First: this is the last moment at which nobody else can have changed what is there.
    with holding(live.client.parent.resolve()) as above, _opened(live, above) as job:
        yield job


@contextlib.contextmanager
def _opened(live: Live, above: int) -> Iterator[Open]:
    check_python(live.client_python)
    grants = settle(live.recipe, live.agent, live.registry)
    live = replace(live, brief=ready(live.brief, live.recipe, live.agent))
    check_clone(live.clone)
    base = git("rev-parse", "--verify", f"{live.base}^{{commit}}", cwd=live.clone)
    live.out.mkdir(mode=0o700, parents=True)
    # Of an earlier job, or put there by the project: its files would be used instead of ours.
    os.mkdir(live.client.name, dir_fd=above)
    turn, is_over, before = threading.Lock(), threading.Event(), _stored(live.clone)

    @contextlib.contextmanager
    def copied(start: Start) -> Iterator[Exact]:
        # One at a time: each needs room for the whole project.
        with turn:
            if is_over.is_set():
                # The end of the job waits for everyone who is in this line.
                msg = "the job is over"
                raise RequestRefusedError(msg)
            # With room for this copy and for the one at the end.
            limits = live.files.limits
            if _stored(live.clone) - before > limits.job_bytes - 2 * limits.most_stored:
                msg = f"this job may not store more than {limits.job_bytes} bytes for its builds"
                raise BadFilesError(msg)
            with live.files.copied(live.clone, start, live.out) as copy:
                yield copy.files

    problems = list[str]()
    with contextlib.ExitStack() as ours:
        checkout = ours.enter_context(checked_out(live.clone, live.out))
        start = start_from(checkout, base)
        submission = Submission(
            *(checkout, base, (), (), ()), is_over=is_over, copied=partial(copied, start)
        )
        desk = _desk(live, grants, checkout, submission)
        job = Open(live.client / "tool")
        try:
            with contextlib.ExitStack() as serving:
                place = serving.enter_context(holding(Path(live.client.name), above))
                serving.enter_context(desk.open(place, live.client_python))
                yield job
                with noting(problems, Step.CLOSE):
                    serving.close()
        finally:
            # No request is running any more. Also if the caller failed: the agent may have worked.
            with noting(problems, Step.CLOSE):
                ours.close()
            job.done = _finished(live, start, desk, problems)
    if desk.broken:
        raise desk.broken


def _stored(clone: Path) -> int:
    """The bytes of all objects, also of those that no commit uses."""
    said = git("count-objects", "-v", cwd=clone).splitlines()
    sizes = dict(line.split(": ", 1) for line in said)
    return 1024 * sum(int(sizes[kind]) for kind in ("size", "size-pack", "size-garbage"))


def _desk(live: Live, grants: dict[str, Grant], checkout: Path, submission: Submission) -> Desk:
    builders = builders_for(grants, repo=live.repo, checkout=checkout, out=live.out, job=live.job)
    desk = Desk(
        *(live.job, grants, builders, submission, live.out / "calls.jsonl"),
        only_shows=shows_only(live.recipe.visual),
    )
    desk.record.touch()
    return desk


def _finished(live: Live, start: Start, desk: Desk, problems: list[str]) -> JsonObject:
    commit: str | None = None
    done: JsonObject = {
        "schema": "syn137.job/v1",
        "job": live.job,
        "agent": live.agent,
        "repo": live.repo,
        "base": start.commit,
        "commit": None,
        # To compare with a commit of the same files that somebody else made.
        "tree": None,
        "passed": [],
        # The first of them, and how many there are.
        "left_out": [],
        "left_out_in_all": 0,
        "detail": "",
    }
    if desk.broken:
        problems.append("the broker failed")
    with contextlib.ExitStack() as copying:
        with noting(problems, Step.COMMIT):
            copy = copying.enter_context(live.files.copied(live.clone, start, live.out))
            commit = commit_tree(live.clone, start.commit, copy.files)
            done |= {"commit": commit, "passed": [*desk.passed.get(commit, [])]}
            done["left_out"] = [printable(name) for name in copy.left_out[:MOST_NAMED]]
            done["left_out_in_all"] = len(copy.left_out)
        with noting(problems, Step.COPY):
            copying.close()
    if commit:
        with noting(problems, Step.REF):
            git("update-ref", f"refs/syn/jobs/{live.job}", commit, cwd=live.clone)
        with noting(problems, Step.TREE):
            done["tree"] = git("rev-parse", f"{commit}^{{tree}}", cwd=live.clone)
    if check := live.recipe.visual:
        end = Ending(desk, live.clone, start.commit, commit, problems)
        done["visual"] = look(check, live.brief, end)
    return conclude(live.out, done, problems)
