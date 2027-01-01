"""Run one command on a copy of a repository, with the tools its recipe asks for."""

from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import Builder, Submission, clean
from syn_recipe.evals.sandbox import python
from syn_recipe.evals.sockets import holding
from syn_recipe.evals.trees import (
    GitError,
    check_clone,
    commit_tree,
    export_base,
    git,
    ignored_files,
    printable,
    restore_git,
)
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.http_call import CONNECTORS
from syn_recipe.jobs.registry import settle
from syn_recipe.jobs.steps import Closing, Step, conclude, noting
from syn_recipe.jobs.visual import Brief, Ending, look, ready, shows_only
from syn_recipe.loader import RecipeError

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from syn_recipe.jobs.registry import Grant
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.runtime.hook_dispatch import JsonObject


# A whole build directory is one entry.
MOST_NAMED = 50


@dataclass(frozen=True)
class Order:
    """``clone`` is a plain, full clone. Its branches and files are never touched."""

    recipe: RecipeExtensions
    agent: str
    registry: Path
    repo: str
    clone: Path
    base: str
    # Must not exist yet. It holds the workspace, the client and the record.
    out: Path
    command: tuple[str, ...]
    wall_limit_s: float
    # What starts the client where ``command`` runs it. Its first line has room for a plain path.
    client_python: str = field(default_factory=python)
    connectors: Path = CONNECTORS
    # For a recipe with a visual check.
    brief: Brief = field(default_factory=Brief)

    def __post_init__(self) -> None:
        check_python(self.client_python)


def check_python(path: str) -> None:
    if not re.fullmatch(r"/[^\s\0]+", path):
        msg = f"{path!r} is no absolute path without spaces"
        raise RecipeError(msg)


@contextlib.contextmanager
def checked_out(clone: Path, out: Path) -> Iterator[Path]:
    """Where the build tool looks at a commit. Only the broker uses it."""
    checkout = Path(tempfile.mkdtemp(prefix="checkout-", dir=out))
    git("worktree", "add", "-q", "--detach", str(checkout), "HEAD", cwd=clone)
    try:
        yield checkout
    finally:
        try:
            git("worktree", "remove", "--force", str(checkout), cwd=clone)
        except (GitError, OSError) as err:
            # It stays. Whoever cleans up needs to know where.
            msg = f"{checkout} could not be removed: {err}"
            raise GitError(msg) from err


@contextlib.contextmanager
def _started(order: Order, workspace: Path, client: Path) -> Iterator[subprocess.Popen[bytes]]:
    """The command, until nothing of it runs any more."""
    env = os.environ | {"PATH": f"{client.parent}{os.pathsep}{os.environ['PATH']}"}
    process = subprocess.Popen(order.command, cwd=workspace, env=env, start_new_session=True)
    try:
        yield process
    finally:
        # Also what it left behind, which could go on writing while the files are committed.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def _exit_code(process: subprocess.Popen[bytes], limit_s: float) -> int | None:
    """How the command ended, or None if it took too long."""
    try:
        return process.wait(timeout=limit_s)
    except subprocess.TimeoutExpired:
        return None


def builders_for(
    grants: Mapping[str, Grant], *, repo: str, checkout: Path, out: Path, job: str
) -> dict[str, Builder]:
    turn = threading.RLock()

    def unchanged() -> None:
        for grant in grants.values():
            grant.check()

    # Only what builds the workspace. Any other tool is simply called.
    return {
        ref: Builder(
            tool=grant.tool,
            repo=repo,
            checkout=checkout,
            owner=job,
            used_jobs=out / "used-jobs",
            unchanged=unchanged,
            clean=lambda text: clean(text, ()),
            env=grant.env(),
            turn=turn,
            says_why=True,
        )
        for ref, grant in grants.items()
        if grant.builds
    }


def run(order: Order) -> JsonObject:
    """What the command left, as a commit on ``base``, and what passed for exactly that commit."""
    grants = settle(order.recipe, order.agent, order.registry)
    brief = ready(order.brief, order.recipe, order.agent)
    check_clone(order.clone)
    base = git("rev-parse", "--verify", f"{order.base}^{{commit}}", cwd=order.clone)
    order.out.mkdir(mode=0o700, parents=True)
    job, workspace = uuid.uuid4().hex, order.out / "workspace"
    export_base(order.clone, base, workspace)
    with Closing() as serving:
        checkout = serving.enter(checked_out(order.clone, order.out))
        builders = builders_for(grants, repo=order.repo, checkout=checkout, out=order.out, job=job)
        desk = Desk(
            job,
            grants,
            builders,
            Submission(workspace, base, (), (), ()),
            order.out / "calls.jsonl",
            connectors=order.connectors,
            only_shows=shows_only(order.recipe.visual),
        )
        desk.record.touch()
        client = order.out / "bin/tool"
        client.parent.mkdir()
        place = serving.enter(holding(client.parent))
        serving.enter(desk.open(place, order.client_python))
        command = serving.enter(_started(order, workspace, client))
        code = _exit_code(command, order.wall_limit_s)
    done = _finished(order, brief, desk, code, serving.problems)
    if desk.broken:
        raise desk.broken
    return done


def _finished(
    order: Order, brief: Brief, desk: Desk, code: int | None, problems: list[str]
) -> JsonObject:
    job, base, workspace = desk.job, desk.submission.base, order.out / "workspace"
    commit: str | None = None
    done: JsonObject = {
        "schema": "syn137.job/v1",
        "job": job,
        "agent": order.agent,
        "repo": order.repo,
        "base": base,
        "exit_code": code,
        "commit": None,
        "passed": [],
        "left_out": [],
        "detail": "" if code is not None else f"stopped after {order.wall_limit_s:g} s",
    }
    if desk.broken:
        problems.append("the broker failed")
    # An agent can also have removed the whole directory.
    with noting(problems, Step.COMMIT):
        # The agent could have named programs in its own repository's settings.
        restore_git(order.clone, base, workspace)
        commit = commit_tree(order.clone, base, workspace)
        # The same files on the same base are the same commit.
        done |= {"commit": commit, "passed": [*desk.passed.get(commit, [])]}
    if commit:
        with noting(problems, Step.REF):
            # Or git would clean it up one day.
            git("update-ref", f"refs/syn/jobs/{job}", commit, cwd=order.clone)
        with noting(problems, Step.LEFT_OUT):
            ignored = ignored_files(order.clone, commit, workspace)[:MOST_NAMED]
            done["left_out"] = [printable(name) for name in ignored]
    if check := order.recipe.visual:
        done["visual"] = look(check, brief, Ending(desk, order.clone, base, commit, problems))
    return conclude(order.out, done, problems)
