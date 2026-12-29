"""Run one command on a copy of a repository, with the tools its recipe asks for."""

from __future__ import annotations

import contextlib
import json
import os
import signal
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import Builder, Submission, clean
from syn_recipe.evals.sandbox import python
from syn_recipe.evals.trees import (
    GitError,
    check_clone,
    commit_tree,
    export_base,
    git,
    printable,
    restore_git,
    write_whole,
)
from syn_recipe.jobs.broker import Desk
from syn_recipe.jobs.registry import settle

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from syn_recipe.jobs.registry import Grant
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue


# A whole build directory is one entry.
_MOST_NAMED = 50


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


@contextlib.contextmanager
def _checkout(clone: Path, out: Path) -> Iterator[Path]:
    """Where the build tool looks at a commit. Only the broker uses it."""
    checkout = Path(tempfile.mkdtemp(prefix="checkout-", dir=out))
    git("worktree", "add", "-q", "--detach", str(checkout), "HEAD", cwd=clone)
    try:
        yield checkout
    finally:
        git("worktree", "remove", "--force", str(checkout), cwd=clone)


def _run(order: Order, workspace: Path, client: Path) -> int | None:
    """How the command ended, or None if it took too long."""
    env = os.environ | {"PATH": f"{client.parent}{os.pathsep}{os.environ['PATH']}"}
    process = subprocess.Popen(order.command, cwd=workspace, env=env, start_new_session=True)
    try:
        return process.wait(timeout=order.wall_limit_s)
    except subprocess.TimeoutExpired:
        return None
    finally:
        # Also what it left behind, which could go on writing while the files are committed.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def _builders(
    order: Order, grants: Mapping[str, Grant], checkout: Path, job: str
) -> dict[str, Builder]:
    turn = threading.RLock()

    def unchanged() -> None:
        for grant in grants.values():
            grant.check()

    return {
        ref: Builder(
            tool=grant.tool,
            repo=order.repo,
            checkout=checkout,
            owner=job,
            used_jobs=order.out / "used-jobs",
            unchanged=unchanged,
            clean=lambda text: clean(text, ()),
            env=grant.env(),
            turn=turn,
            says_why=True,
        )
        for ref, grant in grants.items()
    }


def _left_out(workspace: Path) -> list[JsonValue]:
    """Files that a ``.gitignore`` keeps out of the commit. No build saw them either."""
    how = ("--others", "--ignored", "--exclude-standard", "--directory", "-z")
    found = git("ls-files", *how, cwd=workspace).split("\0")
    names: list[JsonValue] = [printable(name) for name in found if name]
    return names[:_MOST_NAMED]


def run(order: Order) -> JsonObject:
    """What the command left, as a commit on ``base``, and what passed for exactly that commit."""
    grants = settle(order.recipe, order.agent, order.registry)
    check_clone(order.clone)
    base = git("rev-parse", "--verify", f"{order.base}^{{commit}}", cwd=order.clone)
    order.out.mkdir(mode=0o700, parents=True)
    job, workspace = uuid.uuid4().hex, order.out / "workspace"
    export_base(order.clone, base, workspace)
    with _checkout(order.clone, order.out) as checkout:
        builders = _builders(order, grants, checkout, job)
        desk = Desk(
            job,
            grants,
            builders,
            Submission(workspace, base, (), "", ()),
            order.out / "calls.jsonl",
        )
        desk.record.touch()
        with desk.open(order.out / "bin", python()) as client:
            code = _run(order, workspace, client)
    if desk.broken:
        raise desk.broken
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
    try:
        # The agent could have named programs in its own repository's settings.
        restore_git(order.clone, base, workspace)
        commit = commit_tree(order.clone, base, workspace)
        # Named, or git would clean it up one day.
        git("update-ref", f"refs/syn/jobs/{job}", commit, cwd=order.clone)
        left_out = _left_out(workspace)
    except GitError as err:
        # The command ran, so this is how the job ended, and no refusal of it.
        done["detail"] = clean(f"its files cannot be committed: {err}", ())
    else:
        # The same files on the same base are the same commit.
        done |= {"commit": commit, "passed": [*desk.passed.get(commit, [])]}
        done["left_out"] = left_out
    write_whole(order.out / "job.json", json.dumps(done, indent=2) + "\n")
    return done
