"""Serve the tools of a job whose agent somebody else runs, in files that both of us see.

``run`` starts a command itself. A platform that starts its agents in containers of its own uses
this instead: it opens the job when the project is checked out and before the agent starts, and
closes it when the agent has ended.
"""

from __future__ import annotations

import contextlib
import json
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import Submission, clean
from syn_recipe.evals.trees import GitError, check_clone, commit_tree, git, printable, write_whole
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import settle
from syn_recipe.jobs.run import MOST_NAMED, builders_for, check_python, checked_out

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from syn_recipe.jobs.registry import Grant
    from syn_recipe.jobs.snapshot import Shared
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue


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
    git("fetch", *how, str(checkout.resolve()), *wanted, cwd=clone)
    git("remote", "add", "origin", url, cwd=clone)
    base = git("rev-parse", ours, cwd=clone)
    git("update-ref", "--no-deref", "HEAD", base, cwd=clone)
    return base


@contextlib.contextmanager
def opened(live: Live) -> Iterator[Open]:
    """Answer the agent until the block ends, and then say what passed for its last files."""
    check_python(live.client_python)
    grants = settle(live.recipe, live.agent, live.registry)
    check_clone(live.clone)
    base = git("rev-parse", "--verify", f"{live.base}^{{commit}}", cwd=live.clone)
    live.out.mkdir(mode=0o700, parents=True)
    # Of an earlier job, or put there by the project: its files would be used instead of ours.
    live.client.mkdir()
    turn = threading.Lock()

    @contextlib.contextmanager
    def copied() -> Iterator[Path]:
        # One at a time: each needs room for the whole project.
        with turn, live.files.copied(live.clone, base, live.out) as copy:
            yield copy.tree

    with checked_out(live.clone, live.out) as checkout:
        desk = _desk(live, grants, checkout, Submission(checkout, base, (), "", (), copied=copied))
        with desk.open(live.client, live.client_python, leave=True) as client:
            job = Open(client)
            yield job
        # No request is running any more.
        job.done = _finished(live, base, desk)
    if desk.broken:
        raise desk.broken


def _desk(live: Live, grants: dict[str, Grant], checkout: Path, submission: Submission) -> Desk:
    builders = builders_for(grants, repo=live.repo, checkout=checkout, out=live.out, job=live.job)
    desk = Desk(live.job, grants, builders, submission, live.out / "calls.jsonl")
    desk.record.touch()
    return desk


def _finished(live: Live, base: str, desk: Desk) -> JsonObject:
    done: JsonObject = {
        "schema": "syn137.job/v1",
        "job": live.job,
        "agent": live.agent,
        "repo": live.repo,
        "base": base,
        "commit": None,
        "passed": [],
        "left_out": [],
        "detail": "",
    }
    try:
        with live.files.copied(live.clone, base, live.out) as copy:
            commit = commit_tree(live.clone, base, copy.tree)
            left_out: list[JsonValue] = [printable(n) for n in copy.left_out[:MOST_NAMED]]
        git("update-ref", f"refs/syn/jobs/{live.job}", commit, cwd=live.clone)
    except (GitError, OSError) as err:
        done["detail"] = clean(f"its files cannot be committed: {err}", ())
    else:
        passed = [] if desk.broken else desk.passed.get(commit, [])
        done |= {"commit": commit, "passed": [*passed], "left_out": left_out}
    write_whole(live.out / "job.json", json.dumps(done, indent=2) + "\n")
    return done
