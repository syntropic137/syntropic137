"""Run one trial: give the agent a task, then grade what it left behind."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import re
import secrets
import shlex
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import Layout, Root
from syn_recipe.bundle import (
    BundleChangedError,
    GateResult,
    bundle_digest,
    compile_recipe,
    exit_gates,
    run_exit_gate,
    tree_digest,
    verify_bundle,
)
from syn_recipe.evals import harness
from syn_recipe.evals.broker import Builder, Submission, clean, serve
from syn_recipe.evals.grading import (
    Grade,
    KeptReportError,
    NoVerdictError,
    Reference,
    UnusableTaskError,
    grade,
    kept_jobs,
    make_reference,
    submit,
)
from syn_recipe.evals.pack import (
    SCORED,
    Effective,
    Outcome,
    Quality,
    Row,
    is_named_like_a_test,
)
from syn_recipe.evals.sandbox import (
    Bubblewrap,
    Host,
    SandboxError,
    View,
    fingerprint,
    overlap,
    python,
)
from syn_recipe.evals.trees import (
    BadFilesError,
    GitError,
    check_clone,
    check_path,
    export_base,
    export_submission,
    git,
    printable,
    repository_dirs,
    restore_git,
    write_whole,
)
from syn_recipe.manifest import ToolManifest
from syn_recipe.tools import InvalidCallError, build_argv

if TYPE_CHECKING:
    from collections.abc import Iterator

    from syn_recipe.adapters.base import HarnessAdapter
    from syn_recipe.evals.harness import Session
    from syn_recipe.evals.pack import Arm, Pack, Task
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.manifest import Hook


# Enough to see what happened; the logs are kept beside the row.
_DETAIL = 500


# A gate runs without network credentials, so three silent tries are not a passing outage.
_GATE_TRIES = 3
# Linux reads no more of the first line of a script.
_LONGEST_INTERPRETER = 250
_ENVIRONMENT = "agent environment"
# This package. The agent gets its build client, hook runner and prompt from it, and it grades.
_OURS = Path(__file__).resolve().parents[1]
# What an experiment is bound to from its beginning.
_NAMES = {
    "pack_sha": "pack",
    "recipe_sha": "recipe",
    "recipe_place_sha": "directory of the recipe",
    "package_sha": "version of this package",
    "build_env_sha": "build environment (--build-env, --build-secret, or PATH and the like)",
}
# In OUT: every session that was started. Its own directory may lose files.
_SESSIONS = "sessions"
_NOT_RUN = "not-run"
# In OUT: every build job that was seen.
_JOBS = "used-jobs"
# In OUT: the names of the variables whose values are hidden.
_REDACTED = "bound/redacted names"
# In a session's directory: its owner has seen that it has no result, and goes on without.
_GIVEN_UP = "given-up"


class ExperimentChangedError(RuntimeError):
    """The pack or the recipe is not the one this output directory was started with."""


def _set_umask() -> None:
    """The same for every arm: it decides the permissions of every file that git writes out.

    What the caller wants to keep private is safe all the same, because others cannot enter OUT.
    """
    os.umask(0o022)


def _refuse_open(out: Path) -> None:
    """The harness's own log is kept as it is, and nobody knows what it holds."""
    about = out.stat()
    if about.st_uid != os.getuid() or stat.S_IMODE(about.st_mode) & 0o077:
        msg = f"others can look into {out}, which will hold what the agents say; chmod 700 it"
        raise ExperimentChangedError(msg)


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _started_with(out: Path) -> dict[str, str]:
    path = out / "experiment.json"
    return json.loads(path.read_text()) if path.exists() else {}


def experiment_of(out: Path, pack: Pack) -> str:
    """The id of the experiment in ``out``, which has to be one with this pack."""
    started = _started_with(out)
    if "id" not in started or started.get("pack_sha") != pack.sha:
        msg = f"{out} holds no experiment with this {pack.name}"
        raise ExperimentChangedError(msg)
    return started["id"]


def _listed(out: Path, name: str) -> list[str]:
    """The lines of a list that every experiment has from its beginning, even if it is empty.

    Its first line is the experiment's id. So a list that got lost is not taken for an empty one.
    """
    started, path = _started_with(out), out / name
    lines = path.read_text().splitlines() if path.exists() else []
    if started and lines[:1] != [started.get("id")]:
        msg = f"{path} is gone or from another experiment; put the right one back"
        raise ExperimentChangedError(msg)
    return lines[1:]


def _sessions(out: Path) -> dict[str, str]:
    """The name of every session that was started, and what it was for."""
    lines = (line.partition(" ") for line in _listed(out, _SESSIONS))
    # The last line about a session counts.
    return {name: slot for name, slot in {n: s for n, _, s in lines}.items() if slot != _NOT_RUN}


def _check_sessions(out: Path) -> None:
    """The list of sessions and their directories have to agree."""
    # What only a session leaves behind. An empty log is from one that could not start.
    traces = (*out.glob("trials/*/row.json"), *out.glob("trials/*/harness.*"))
    for path in traces:
        if path.stat().st_size and path.parent.name not in _sessions(out):
            msg = f"{path} is from a session that {out / _SESSIONS} does not list; put that back"
            raise ExperimentChangedError(msg)
    for name, slot in _sessions(out).items():
        # Otherwise a loss or its cost could disappear, and the arm would get another chance.
        home = out / "trials" / name
        if not home.is_dir():
            msg = f"the session {name} was started here, but its directory is gone; put it back"
            raise ExperimentChangedError(msg)
        if not any((home / known).exists() for known in ("row.json", _GIVEN_UP)):
            msg = (
                f"{home} holds a session without a row, for {slot}. If it is not still running, "
                f"look at it, then make a file {_GIVEN_UP} in it to go on without its result"
            )
            raise ExperimentChangedError(msg)


def _attempts(out: Path) -> list[tuple[Path, Row]]:
    """Every finished attempt, oldest first. Each is one file, whole or absent."""
    found = [(p, Row.model_validate_json(p.read_text())) for p in out.glob("trials/*/row.json")]
    claim = out / "experiment.json"
    started_with = _started_with(out)
    bound = out / "bound" / _ENVIRONMENT
    environment = _digest(bound.read_text()) if bound.exists() else None
    for path, row in found:
        ours = {"pack_sha": row.pack_sha, "recipe_sha": row.effective.recipe_sha}
        if row.attempt != path.parent.name:
            msg = f"{path} is a copy of the attempt {row.attempt}"
            raise ExperimentChangedError(msg)
        ours["id"] = row.experiment
        if any(started_with.get(key) != value for key, value in ours.items()):
            msg = f"{path} is from another experiment than {claim}"
            raise ExperimentChangedError(msg)
        if row.effective.environment_sha != environment:
            msg = f"{path} is from an agent that had another environment than {bound}"
            raise ExperimentChangedError(msg)
    _check_sessions(out)
    return sorted(found, key=lambda attempt: attempt[1].started_at)


def read_rows(out: Path) -> list[Row]:
    return [row for _, row in _attempts(out)]


@dataclass(frozen=True)
class Runner:
    """``clone`` is a real clone of the pack's repository. Its branches are never touched."""

    pack: Pack
    recipe: RecipeExtensions
    clone: Path
    out: Path
    # Only needed to run trials.
    host: Host | None = None
    # The pack's own file: it names the fix and the hidden tests.
    pack_file: Path | None = None

    def claim(self) -> None:
        """Bind the output directory to this exact pack and recipe, or refuse."""
        _set_umask()
        check_path()
        if self.out.resolve().is_relative_to(self.recipe.root.resolve()):
            msg = f"{self.out} is inside the recipe, which must not change during a run"
            raise ExperimentChangedError(msg)
        self._refuse_links()
        # The tool runs inside the agent's files. An interpreter could load its module from there.
        manifest = self.recipe.tool(self.pack.build_tool).manifest
        if not (isinstance(manifest, ToolManifest) and manifest.command.startswith("./")):
            msg = (
                f"the command of {self.pack.build_tool} must be a file in the recipe, as in ./build"
            )
            raise SandboxError(msg)
        ours = {
            "pack_sha": self.pack.sha,
            "recipe_sha": tree_digest(self.recipe.root.resolve()),
            # Its programs can look at where they are.
            "recipe_place_sha": _digest(str(self.recipe.root.resolve())),
            "package_sha": tree_digest(_OURS, but_not="__pycache__"),
            "build_env_sha": _digest(self._host_for_builds().describe_tool_env()),
        }
        if not (self.out / "experiment.json").exists():
            self._begin(ours)
        started = _started_with(self.out)
        if other := [_NAMES[key] for key, sha in ours.items() if started.get(key) != sha]:
            msg = f"{self.out} was started with another {', '.join(other)}; use a new directory"
            raise ExperimentChangedError(msg)
        _listed(self.out, _JOBS)

    def _refuse_links(self) -> None:
        # Answers behind a link would be in a place that nobody hides from the agent. What the
        # agent itself made is further down, in its workspace and home.
        ours = ("*", "references/*", "reports/*", "reports/*/*", "bound/*", "used-jobs/*")
        for pattern in (*ours, "trials/*", "trials/*/*", "trials/*/reports/*"):
            for path in self.out.glob(pattern):
                if path.is_symlink():
                    msg = (
                        f"{path} is a link, so results would be kept elsewhere; use a new directory"
                    )
                    raise SandboxError(msg)
        # A digest does not follow links, so a change behind one would go unseen.
        links = [p for p in self.recipe.root.resolve().rglob("*") if p.is_symlink()]
        if links:
            msg = f"{links[0]} is a link; a recipe for an experiment has to hold its own files"
            raise ExperimentChangedError(msg)

    def _host_for_builds(self) -> Host:
        # Without a host no trial can run, but references can be made.
        return self.host or Host(Bubblewrap())

    def _begin(self, ours: dict[str, str]) -> None:
        """Only in an empty directory. Somebody's files may have our names, so none is replaced."""
        path = self.out / "experiment.json"
        for found in self.out.rglob("*"):
            if found != self.out / "lock":
                msg = (
                    f"{self.out} has no {path.name}, but it holds {found}. Use a new directory, "
                    f"or put {path.name} back if there are results in it"
                )
                raise ExperimentChangedError(msg)
        self.out.mkdir(mode=0o700, parents=True, exist_ok=True)
        _refuse_open(self.out)
        (self.out / _REDACTED).parent.mkdir(exist_ok=True)
        # The id tells apart two experiments with the same pack and recipe. Their references,
        # tools and harnesses can differ all the same.
        identity = uuid.uuid4().hex
        for name in (_SESSIONS, _JOBS, _REDACTED):
            write_whole(self.out / name, f"{identity}\n")
        write_whole(path, json.dumps(ours | {"id": identity}))

    def _refuse_foreign(self, task: Task, arm: Arm | None = None, trial: int = 1) -> None:
        """Rows carry the pack's digest, so only what is in the pack may run."""
        is_ours = task in self.pack.tasks and (arm is None or arm in self.pack.arms)
        if not (is_ours and 1 <= trial <= self.pack.protocol.trials_per_arm):
            msg = f"{task.id}/{arm.id if arm else '-'}/{trial} is not from this {self.pack.name}"
            raise ExperimentChangedError(msg)

    def _clean(self, text: str) -> str:
        return clean(text, self.host.hidden_names if self.host else ())

    def _hidden(self) -> tuple[Path, ...]:
        """Everything that holds an answer. Raises if the recipe does: agents get copies of it."""
        check_clone(self.clone)
        # The agent's own files are not among these: it may link them as it likes.
        kept = ("references/*", "reports/*/*", "trials/*/reports/*", "trials/*/*.json")
        files = [path for pattern in kept for path in self.out.glob(pattern)]
        for path in (*files, *((self.pack_file,) if self.pack_file else ())):
            if path.stat().st_nlink > 1:
                msg = f"{path} has a second name (a hard link), which the agent could see"
                raise SandboxError(msg)
        recipe = self.recipe.root.resolve()
        answers = (
            *(self.clone.resolve(), self.out.resolve()),
            *repository_dirs(self.clone),
            *((self.pack_file.resolve(),) if self.pack_file else ()),
        )
        for path in answers:
            if overlap(path, recipe):
                msg = f"{path} and the recipe overlap, so the agent could get a copy of an answer"
                raise SandboxError(msg)
        return (*answers, recipe)

    def _experiment(self) -> str:
        return _started_with(self.out).get("id", "")

    def _owner(self, what: str) -> str:
        return f"{self._experiment()} {what}"

    def builder(self, home: Path, what: str) -> Builder:
        """With a checkout of its own in ``home``.

        Always a new one, because an interruption can leave one that is locked or half made.
        That one stays: a directory that this process did not make is never deleted.
        """
        check_clone(self.clone)
        # Absolute: git runs in the clone, the build tool elsewhere.
        checkout = Path(tempfile.mkdtemp(prefix="checkout-", dir=home.resolve()))
        git("worktree", "add", "-q", "--detach", str(checkout), "HEAD", cwd=self.clone)
        builder = Builder(
            self.recipe.tool(self.pack.build_tool),
            self.pack.repo,
            checkout,
            self._owner(what),
            self.out.resolve() / _JOBS,
            self.claim,
            self._clean,
            self._host_for_builds().tool_env(),
        )
        jobs: set[str] = set()
        # A runner that was stopped may have kept a verdict without marking its job.
        places = {f"reference {path.name}": path for path in self.out.glob("reports/*")}
        places |= {f"trial {p.parent.name}": p for p in self.out.glob("trials/*/reports")}
        for whose, kept in places.items():
            for job in kept_jobs(kept, self._owner(whose)):
                if job in jobs:
                    msg = f"{kept} holds a verdict of job {job}, which is stored twice"
                    raise KeptReportError(msg)
                jobs.add(job)
                builder.mark_used(job, self._owner(whose))
        # The agents' own builds are in the rows. None may grade anything later.
        for row in read_rows(self.out):
            for job in row.quality.build_jobs:
                builder.mark_used(job)
            for job in row.quality.grading_jobs:
                builder.mark_used(job, self._owner(f"trial {row.attempt}"))
        # Otherwise a failure could get lost, and a flaky solution would get another chance.
        if lost := builder.jobs_kept_for(builder.owner) - jobs:
            msg = f"the stored verdict of {', '.join(sorted(lost))} for this {what} is gone"
            raise KeptReportError(msg)
        return builder

    def reference(self, task: Task) -> Reference:
        """Made once per task and kept. Raises UnusableTaskError for a task that proves nothing."""
        self.claim()
        self._refuse_foreign(task)
        self._keep_redacting()
        path = self.out / "references" / f"{task.id}.json"
        self._try_operations(task)
        if path.exists():
            kept = Reference.model_validate_json(path.read_text())
            if not kept.is_for(task) or kept.owner != self._owner(f"reference {task.id}"):
                msg = f"{path} is not about {task.id} as this pack has it"
                raise KeptReportError(msg)
            return kept
        builder = self.builder(self.out, f"reference {task.id}")
        try:
            found = make_reference(self.pack, task, builder, self.out / "reports" / task.id)
        finally:
            self._discard(builder)
        path.parent.mkdir(parents=True, exist_ok=True)
        write_whole(path, found.model_dump_json(indent=2))
        return found

    def prepare(self, task: Task) -> None:
        """All that has to be right before a session is paid for."""
        self.reference(task)
        if self.host is None:
            msg = "running a trial needs a host with a sandbox"
            raise SandboxError(msg)
        if re.search(r"\s", python()) or len(os.fsencode(python())) > _LONGEST_INTERPRETER:
            msg = f"{python()} cannot start a script: its path has a space or is too long"
            raise SandboxError(msg)
        self._bind(_ENVIRONMENT, self.host.describe())
        tried, owner = self.out / "references" / f"{task.id}.gates", self._owner(f"gates {task.id}")
        if tried.exists() and tried.read_text() == owner:
            return
        hidden = self._hidden()
        for hook in exit_gates(self.recipe):
            # It sees the tests that the grader adds too, and may refuse any work with them.
            gate = self._gate_on_the_fix(hook, hidden, task)
            if not gate.passed:
                why = self._clean(gate.detail)[:_DETAIL]
                msg = f"{task.id}: exit gate {hook.id} does not let the merged fix through: {why}"
                raise UnusableTaskError(msg)
        self.claim()
        write_whole(tried, owner)

    def _gate_on_the_fix(
        self, hook: Hook, hidden: tuple[Path, ...], task: Task, tries: int = _GATE_TRIES
    ) -> GateResult:
        trials = self.out.resolve() / "trials"
        trials.mkdir(exist_ok=True)
        # As long a path as a submission gets, because a socket's path may have only 107 bytes.
        # A trial has a name of 16 characters, and tempfile adds 8 to the prefix.
        with tempfile.TemporaryDirectory(
            prefix=secrets.token_hex(4), dir=trials, ignore_cleanup_errors=True
        ) as home:
            place = Path(tempfile.mkdtemp(prefix=f"gate-{hook.id}-", dir=home))
            gate = self._gate(hook, place, hidden, task, task.gold)
        again = not gate.has_verdict and tries > 1
        return self._gate_on_the_fix(hook, hidden, task, tries - 1) if again else gate

    def _discard(self, builder: Builder) -> None:
        # Whatever the build tool left there, it is in nobody's way.
        with contextlib.suppress(GitError):
            git("worktree", "remove", "--force", str(builder.checkout), cwd=self.clone)

    def _try_operations(self, task: Task) -> None:
        """Before anything is paid for: every arm is told to use these."""
        tool = self.recipe.tool(self.pack.build_tool)
        # A submission has a new sha, which nobody knows yet. So a made-up one has to do too.
        shas = (task.base, hashlib.sha1(b"a submission", usedforsecurity=False).hexdigest())
        operations = (self.pack.report_operation, *self.pack.agent_operations)
        for operation, sha in itertools.product(operations, shas):
            try:
                inputs = {"repo": self.pack.repo, "sha": sha, "package": task.package}
                build_argv(tool, operation, inputs)
            except InvalidCallError as err:
                msg = f"{task.id}: {self.pack.build_tool} cannot do what the pack asks for: {err}"
                raise UnusableTaskError(msg) from err

    def is_done(self, task: Task, arm: Arm, trial: int) -> bool:
        self.claim()
        key = (task.id, arm.id, trial)
        return any(
            (r.task, r.arm, r.trial) == key and r.outcome in SCORED for r in read_rows(self.out)
        )

    def run_trial(self, task: Task, arm: Arm, trial: int) -> Row:
        """Grade a submission that is still waiting for its verdict, or else get a new one."""
        self._refuse_foreign(task, arm, trial)
        if self.is_done(task, arm, trial):
            msg = f"{arm.id}/{task.id}/{trial} already has a result"
            raise ExperimentChangedError(msg)
        self._keep_redacting()
        for path, row in _attempts(self.out):
            is_this = (row.task, row.arm, row.trial) == (task.id, arm.id, trial)
            if is_this and row.outcome is Outcome.INFRA:
                return self._grade(path.parent.resolve(), row, task)
        return self._new_trial(task, arm, trial)

    def _grade(self, home: Path, row: Row, task: Task) -> Row:
        """The agent is done and paid for, and its work is fixed. Only the verdict is missing."""
        if row.gates_pending:
            row = self._pass_gates(home, task, row)
        builder = self.builder(home, f"trial {home.name}")
        outcome, graded = self._verdict(home, task, builder, row)
        self.claim()
        jobs = kept_jobs(home / "reports", builder.owner)
        done = row.model_dump(by_alias=True) | {
            "outcome": outcome,
            "quality": Quality(
                fail_to_pass=graded.fail_to_pass,
                pass_to_pass=graded.pass_to_pass,
                build_passed=graded.build_passed,
                invariant_violations=len(row.rules_broken),
                build_jobs=row.quality.build_jobs,
                grading_jobs=jobs,
            ),
            "detail": self._clean("; ".join(filter(None, [graded.detail, *row.rules_broken])))[
                :_DETAIL
            ],
        }
        row = Row.model_validate(done)
        # The row first: whatever stops the rest, the result is kept.
        write_whole(home / "row.json", row.model_dump_json(by_alias=True, indent=2))
        self._discard(builder)
        return row

    def _submit(
        self, task: Task, builder: Builder, workspace: Path, ours: tuple[str, ...], name: str
    ) -> str:
        """Tell files that git cannot handle, which is a result, from trouble with git itself."""

        def checked() -> str:
            commit = submit(task, builder, workspace, ours, name)
            # Now, because the grader needs a copy later, when no result could be given any more.
            with tempfile.TemporaryDirectory() as tmp:
                export_submission(self.clone, task.base, commit, Path(tmp, "copy"))
            return commit

        try:
            return checked()
        except BadFilesError:
            raise
        except (GitError, OSError):
            with tempfile.TemporaryDirectory() as tmp:
                untouched = Path(tmp, "base")
                export_base(self.clone, task.base, untouched)
                # Raises if it is git. Otherwise once more, in case that was over quickly.
                submit(task, builder, untouched, (), f"{name}-check")
        try:
            return checked()
        except (GitError, OSError) as err:
            msg = f"git cannot commit or copy these files: {err}"
            raise BadFilesError(msg) from err

    def _our_files(self, adapter: HarnessAdapter, layout: Layout) -> tuple[str, ...]:
        """What compiling put into the workspace. It is not the agent's work."""
        hooks = self.recipe.hooks.hooks if self.recipe.hooks else ()
        files = adapter.compile(hooks, layout).files
        return tuple(f.path for f in files if f.root is Root.WORKSPACE)

    def _bind(self, what: str, value: str) -> None:
        """Every arm gets the same surroundings, also when the experiment is continued."""
        path = self.out / "bound" / what
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            write_whole(path, value)
        elif path.read_text() != value:
            msg = f"earlier runs in {self.out} had another {what}: {path}"
            raise ExperimentChangedError(msg)

    def _keep_redacting(self) -> None:
        """A credential that was hidden once stays hidden. More can be added at any time."""
        names = {*self.host.hidden_names} if self.host else set[str]()
        if missing := sorted({*_listed(self.out, _REDACTED)} - names):
            msg = f"earlier runs in {self.out} also hid {', '.join(missing)}; name it again"
            raise ExperimentChangedError(msg)
        lines = (self._experiment(), *sorted(names))
        write_whole(self.out / _REDACTED, "".join(f"{line}\n" for line in lines))

    def _new_trial(self, task: Task, arm: Arm, trial: int) -> Row:
        self.prepare(task)
        if self.host is None:
            msg = "running a trial needs a host with a sandbox"
            raise SandboxError(msg)
        slot = f"{task.id}.{arm.id}.{trial}"
        hidden = self._hidden()
        version = harness.installed_version(arm.harness)
        environment = self.host.describe()
        self._bind(_ENVIRONMENT, environment)
        # An update need not change the version.
        program = harness.program(arm.harness)
        harness_sha = _digest(f"{program} {fingerprint(program)}")
        self._bind(f"{arm.harness} version", f"{version} {harness_sha}")
        started = datetime.now(UTC)
        # The agent sees its own path. That must not say which arm or trial it is.
        name = secrets.token_hex(8)
        home = (self.out / "trials" / name).resolve()
        workspace, bundle, state = home / "workspace", home / "bundle", home / "state"
        export_base(self.clone, task.base, workspace)
        adapter = ADAPTERS[arm.harness]
        layout = Layout(str(bundle), str(state), str(workspace), python=python())
        launch = compile_recipe(
            self.recipe,
            adapter,
            layout,
            installed_version=version,
            bundle_dir=bundle,
            workspace_dir=workspace,
        )
        digest = bundle_digest(bundle)
        hooks = self.recipe.hooks.hooks if self.recipe.hooks else ()
        ours = self._our_files(adapter, layout)
        recipe_sha = tree_digest(self.recipe.root)
        state.mkdir()
        self.host.make_home(home / "home", hidden)
        view = View(
            workspace=workspace,
            writable=(state, home / "home"),
            read_only=(bundle, home / "bin", *(workspace / name for name in ours)),
            hidden=hidden,
        )
        builder = self.builder(home, f"trial {home.name}")
        package = (("package", task.package),)
        submission = Submission(workspace, task.base, ours, package, self.pack.agent_operations)

        def note(starts: bool) -> None:
            with (self.out / _SESSIONS).open("a") as sessions:
                sessions.write(f"{name} {slot if starts else _NOT_RUN}\n")

        with serve(builder, submission, home / "bin", python()) as client:
            session = harness.run(
                arm,
                _prompt(task, client, self.pack.agent_operations),
                launch,
                self.host,
                view,
                home=home / "home",
                wall_limit_s=self.pack.protocol.wall_limit_s,
                budget_usd=self.pack.protocol.cost_limit_usd,
                log=home / "harness.json",
                note=note,
            )
            ended = time.monotonic()
        # Read before grading, which builds too but is not the agent's doing.
        build_wait_s = min(builder.waited_until(ended), session.wall_s)

        # The recipe holds the build tool and the exit gates, so it may not have changed.
        self.claim()
        restore_git(self.clone, task.base, workspace)
        outcome, detail, commit = Outcome.INFRA, "waiting for its verdict", None
        changed: tuple[str, ...] = ()
        if stopped := _stopped(session, builder, budget_usd=self.pack.protocol.cost_limit_usd):
            outcome, detail = stopped
        else:
            try:
                commit = self._submit(task, builder, workspace, ours, name)
                changed = _changed_tests(task, commit, self.clone)
            except BadFilesError as err:
                outcome, detail = Outcome.UNRESOLVED, str(err)
        broken = tuple(_tampering(home / "bundle", workspace, digest))
        row = Row.model_validate(
            {
                "schema": "apss.scorecard-run/v1",
                "experiment": self._experiment(),
                "attempt": name,
                "pack": self.pack.name,
                "pack_sha": self.pack.sha,
                "task": task.id,
                "arm": arm.id,
                "trial": trial,
                "effective": Effective(
                    harness=arm.harness,
                    harness_version=version,
                    model=arm.model,
                    observed_models=tuple(
                        m if m in (arm.model, *arm.helper_models) else self._clean(m)
                        for m in session.models
                    ),
                    effort=arm.effort,
                    recipe_sha=recipe_sha,
                    environment_sha=_digest(environment),
                    harness_sha=harness_sha,
                    hooks_enforced=tuple(h.id for h in hooks),
                ),
                "started_at": started.isoformat(),
                "wall_s": round(session.wall_s, 1),
                "build_wait_s": round(build_wait_s, 1),
                "usage": session.usage,
                "outcome": outcome,
                "quality": Quality(
                    fail_to_pass=False,
                    pass_to_pass=None,
                    build_passed=False,
                    invariant_violations=len(broken),
                    build_jobs=tuple(builder.jobs),
                ),
                "submission": commit,
                "gates_pending": commit is not None,
                "rules_broken": broken,
                "changed_tests": tuple(map(self._clean, changed)),
                "detail": self._clean("; ".join([detail, *broken]))[:_DETAIL],
            }
        )
        # Before the exit gates: from here on, nothing that stops the runner costs a session.
        write_whole(home / "row.json", row.model_dump_json(by_alias=True, indent=2))
        self._discard(builder)
        return self._grade(home, row, task) if row.outcome is Outcome.INFRA else row

    def _pass_gates(self, home: Path, task: Task, row: Row) -> Row:
        """Ask the exit gates that have not answered yet, and write down each answer."""
        if self.host is None:
            msg = "an exit gate needs a sandbox"
            raise SandboxError(msg)
        # After an interruption too, a gate gets the tools and settings it had before.
        self._bind(_ENVIRONMENT, self.host.describe())
        hidden = self._hidden()
        for hook in exit_gates(self.recipe):
            while hook.id not in row.gates_done:
                # A new one for each try. A gate can leave files there that nobody can remove.
                place = Path(tempfile.mkdtemp(prefix=f"gate-{hook.id}-", dir=home))
                gate = self._gate(hook, place, hidden, task, str(row.submission))
                self.claim()
                row = _after_gate(row, gate)
                write_whole(home / "row.json", row.model_dump_json(by_alias=True, indent=2))
        row = row.model_copy(update={"gates_pending": False})
        write_whole(home / "row.json", row.model_dump_json(by_alias=True, indent=2))
        return row

    def _gate(
        self, hook: Hook, home: Path, hidden: tuple[Path, ...], task: Task, commit: str
    ) -> GateResult:
        """What is graded, not what lies around: harnesses and ignored files leave traces.

        Every gate gets a copy of its own, because one may write what the next one looks for.
        """
        if self.host is None:
            msg = "an exit gate needs a sandbox"
            raise SandboxError(msg)
        host, place, empty = self.host, home / "submission", home / "home"
        empty.mkdir()
        export_submission(self.clone, task.base, commit, place)
        recipe = self.recipe.root.resolve()
        inside = View(place, (empty,), (recipe,), hidden)

        def wrap(argv: list[str]) -> list[str]:
            return host.sandbox.wrap(["env", f"HOME={empty}", "TMPDIR=/tmp", *argv], inside)

        return run_exit_gate(self.recipe, hook, str(place), wrap)

    def _verdict(self, home: Path, task: Task, builder: Builder, row: Row) -> tuple[Outcome, Grade]:
        commit, kept = str(row.submission), home / "reports"
        try:
            graded = grade(self.pack, task, self.reference(task), builder, commit, kept)
        except NoVerdictError as err:
            return Outcome.INFRA, Grade(False, None, False, str(err))
        if graded.pass_to_pass is False:
            return Outcome.REGRESSED, graded
        passed = graded.fail_to_pass and graded.pass_to_pass and graded.build_passed
        return (Outcome.RESOLVED if passed and not row.rules_broken else Outcome.UNRESOLVED), graded


def _after_gate(row: Row, gate: GateResult) -> Row:
    tries = row.gate_tries + 1
    # Not left open for ever: the submission may be what makes it hang.
    if not gate.has_verdict and tries < _GATE_TRIES:
        return row.model_copy(update={"gate_tries": tries})
    # Only the name: a tool's own words may quote anything from the workspace.
    how = "refused" if gate.has_verdict else f"gave no verdict in {_GATE_TRIES} tries"
    refusal = () if gate.passed else (f"exit gate {gate.hook} {how}",)
    return row.model_copy(
        update={
            "gates_done": (*row.gates_done, gate.hook),
            "gate_tries": 0,
            "rules_broken": (*row.rules_broken, *refusal),
        }
    )


def _tampering(bundle: Path, workspace: Path, digest: str) -> list[str]:
    try:
        verify_bundle(bundle, workspace, digest)
    except BundleChangedError as err:
        return [str(err)]
    return []


def _changed_tests(task: Task, commit: str, clone: Path) -> tuple[str, ...]:
    """Tests from before the fix that the agent changed and grading did not put back."""
    how = ("--name-only", "--no-renames", "--diff-filter=MDT", "-z")
    names = git("diff", *how, task.base, commit, cwd=clone).split("\0")
    ours = set(names) - {"", *task.trusted_files}
    return tuple(sorted(printable(name) for name in ours if is_named_like_a_test(name)))


def _stopped(
    session: Session, builder: Builder, *, budget_usd: float | None
) -> tuple[Outcome, str] | None:
    """Why there is nothing to grade, if so."""
    if session.problem:
        return Outcome.INVALID, session.problem
    if builder.refused:
        return Outcome.INVALID, "the build tool did not accept a commit that the runner made"
    if session.timed_out and builder.lost:
        return Outcome.INVALID, f"time ran out, and {builder.lost} builds gave no verdict"
    if session.timed_out:
        return Outcome.LIMIT, "wall clock limit"
    return _over_budget(session, budget_usd)


def _over_budget(session: Session, budget_usd: float | None) -> tuple[Outcome, str] | None:
    if budget_usd is None:
        why = "stopped at a cost limit that the pack does not have"
        return (Outcome.INVALID, why) if session.over_budget else None
    # The harness looks at the cost only between requests, so the last one can go over it.
    cost = session.usage.cost_usd
    if cost is None:
        # Also if the harness says that it reached the limit: it may count at another price.
        return Outcome.INVALID, "no list price, so nobody knows if it kept to the cost limit"
    over = session.over_budget or cost > budget_usd
    return (Outcome.LIMIT, "cost limit") if over else None


@contextlib.contextmanager
def exclusive(out: Path) -> Iterator[None]:
    """Two runs in one directory would pay twice for the same trial."""
    _set_umask()
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # Neither emptied nor followed: behind a link it could be a result.
        lock = os.open(out / "lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as err:
        msg = f"cannot lock {out}: {err.strerror}"
        raise ExperimentChangedError(msg) from err
    try:
        about = os.fstat(lock)
        if not stat.S_ISREG(about.st_mode) or about.st_nlink > 1:
            msg = f"{out / 'lock'} is not a file of its own"
            raise ExperimentChangedError(msg)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as err:
            msg = f"another run is using {out}"
            raise ExperimentChangedError(msg) from err
        _refuse_open(out)
        yield
    finally:
        os.close(lock)


def unfinished(out: Path) -> int:
    """Sessions that were interrupted, so that not even their cost is known."""
    return sum(not (out / "trials" / name / "row.json").exists() for name in _sessions(out))


def _prompt(task: Task, client: Path, operations: tuple[str, ...]) -> str:
    parts = [task.prompt.strip()]
    if task.interface:
        parts.append("Keep to these names:\n" + "\n".join(f"- {line}" for line in task.interface))
    test, *others = operations
    more = f"; {', '.join(f'`{name}`' for name in others)} work the same way" if others else ""
    parts.append(
        f"The change belongs in the package `{task.package}`. Do not compile here. To test the "
        f"files as they are now, run `{shlex.join([str(client), test])}`{more}. A build can take several minutes. "
        "Add or update tests for your change. You are done when the package's tests pass."
    )
    return "\n\n".join(parts)
