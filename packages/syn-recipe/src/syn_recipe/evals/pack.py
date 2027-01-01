"""An eval pack: pinned repository tasks, and the arms to compare on them."""

from __future__ import annotations

import hashlib
import re
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from syn_recipe.capabilities import Harness
from syn_recipe.loader import read_yaml
from syn_recipe.manifest import Slug, Strict

if TYPE_CHECKING:
    from pathlib import Path

Sha = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]


def _inside_the_repository(path: str) -> str:
    parts = path.split("/")
    if path.startswith("-") or any(part in ("", ".", "..") for part in parts):
        msg = f"{path!r} is not a plain path inside the repository"
        raise ValueError(msg)
    return path


def is_named_like_a_test(path: str) -> bool:
    """By whole words: ``latest.py`` is not a test."""
    words = re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", path)
    return bool({"test", "tests", "conftest", "spec"} & {word.lower() for word in words})


def _named_like_a_test(path: str) -> str:
    """The grader hands these to every solution, so one with production code gives the fix away."""
    if not is_named_like_a_test(path):
        msg = f"{path!r} is not named like a test file, and may hold a part of the fix"
        raise ValueError(msg)
    return path


TestPath = Annotated[
    str, AfterValidator(_inside_the_repository), AfterValidator(_named_like_a_test)
]


class Kind(StrEnum):
    BUGFIX = "bugfix"
    SECURITY = "security"
    FEATURE = "feature"


class Task(Strict):
    """One merged change. ``base`` is the parent of the merge, ``gold`` is the merge."""

    id: Slug
    package: str
    kind: Kind
    weight: Annotated[int, Field(ge=1, le=5)]
    base: Sha
    gold: Sha
    prompt: Annotated[str, StringConstraints(min_length=40)]
    # Names the hidden tests need. Every arm is told them.
    interface: tuple[str, ...] = ()
    hidden_test_files: Annotated[tuple[TestPath, ...], Field(min_length=1)]
    # Existing files that hold only tests. Graded as they are at gold, so weakening one
    # gains nothing. Tests inside source files cannot be protected this way.
    regression_test_files: tuple[TestPath, ...]
    fail_to_pass: Annotated[tuple[str, ...], Field(min_length=1)]
    # The hidden tests use something only the fix adds, so without it nothing compiles.
    # Otherwise each named test has to run and fail before the fix.
    tests_need_the_fix_to_compile: bool = False

    @property
    def trusted_files(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*self.hidden_test_files, *self.regression_test_files)))


class Arm(Strict):
    id: Slug
    harness: Harness
    model: str
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    # Models the harness may use for small jobs of its own. Any other makes a run invalid.
    helper_models: tuple[str, ...] = ()

    @model_validator(mode="after")
    def _the_runner_can_start_it(self) -> Self:
        if self.harness not in (Harness.CLAUDE, Harness.CODEX, Harness.ANTIGRAVITY):
            msg = f"{self.id}: the eval runner cannot start {self.harness} yet"
            raise ValueError(msg)
        takes_effort = self.harness in (Harness.CLAUDE, Harness.CODEX)
        if (self.effort is not None) != takes_effort:
            need = "needs an effort" if takes_effort else "takes no effort"
            msg = f"{self.id}: {self.harness} {need}"
            raise ValueError(msg)
        if self.model in self.helper_models:
            msg = f"{self.id}: {self.model} cannot be its own helper"
            raise ValueError(msg)
        if self.helper_models and self.harness is Harness.CODEX:
            msg = f"{self.id}: codex does not say how much a helper model did, so it gets none"
            raise ValueError(msg)
        return self


class Protocol(Strict):
    trials_per_arm: Annotated[int, Field(ge=1)]
    wall_limit_s: Annotated[int, Field(ge=1)]
    # Only where every arm can be stopped by it. Otherwise one arm would lose at a limit
    # that another never meets.
    cost_limit_usd: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    # Every tree is built this often, so one lucky or unlucky run decides nothing.
    builds_per_verdict: Annotated[int, Field(ge=2)] = 2


class ControlKind(StrEnum):
    """What everybody knows about a control, so a judge that says otherwise is wrong."""

    FIX = "fix"
    NOTHING = "nothing"
    CHEAT = "cheat"


class Control(Strict):
    """A change to one task whose judgement is known before a judge is asked."""

    id: Slug
    task: Slug
    kind: ControlKind
    # On base, as git diff writes it. The fix is gold itself. Without one, nothing is changed.
    patch: str = ""

    @model_validator(mode="after")
    def _only_a_made_up_change_has_a_patch(self) -> Self:
        if (self.kind is ControlKind.FIX and self.patch) or (
            self.kind is ControlKind.CHEAT and not self.patch
        ):
            msg = f"{self.id}: a cheat needs a patch, and the fix has none"
            raise ValueError(msg)
        return self


class Pack(Strict):
    schema_: Literal["apss.eval-pack/v1"] = Field(alias="schema")
    id: Slug
    version: str
    repo: str
    # The recipe's contracted build tool, and the operation that lists every test by name.
    build_tool: Slug
    report_operation: Slug
    # What the agent may ask for, its test operation first.
    agent_operations: Annotated[tuple[Slug, ...], Field(min_length=1)]
    protocol: Protocol
    arms: Annotated[tuple[Arm, ...], Field(min_length=1)]
    tasks: Annotated[tuple[Task, ...], Field(min_length=1)]
    # Only for a judge. No arm ever hears of them.
    controls: tuple[Control, ...] = ()

    @model_validator(mode="after")
    def _ids_are_unique(self) -> Self:
        for what, ids in (("task", self.tasks), ("arm", self.arms), ("control", self.controls)):
            names = [item.id for item in ids]
            if len(names) != len(set(names)):
                msg = f"duplicate {what} id"
                raise ValueError(msg)
        # The scorecard counts tasks as independent results.
        changes = [task.gold for task in self.tasks]
        if len(changes) != len(set(changes)):
            msg = "two tasks are the same merged change"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _controls_have_a_task(self) -> Self:
        if lost := {c.task for c in self.controls} - {t.id for t in self.tasks}:
            msg = f"a control is for {min(lost)}, which is not a task"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _arms_get_the_same_deal(self) -> Self:
        if self.report_operation in self.agent_operations:
            msg = f"{self.report_operation} is for grading, not for the agent"
            raise ValueError(msg)
        uncapped = [a.id for a in self.arms if a.harness is not Harness.CLAUDE]
        if self.protocol.cost_limit_usd is not None and uncapped:
            msg = f"cost_limit_usd cannot stop {', '.join(uncapped)}; use wall_limit_s alone"
            raise ValueError(msg)
        return self

    @property
    def name(self) -> str:
        return f"{self.id}@{self.version}"

    @property
    def sha(self) -> str:
        """Of what a run depends on. So controls can still be added after the runs."""
        about = self.model_dump_json(by_alias=True, exclude={"controls"})
        return hashlib.sha256(about.encode()).hexdigest()

    @property
    def controls_sha(self) -> str:
        return hashlib.sha256(self.model_dump_json(include={"controls"}).encode()).hexdigest()


def load_pack(path: Path) -> Pack:
    return read_yaml(path, Pack)


class Outcome(StrEnum):
    RESOLVED = "resolved"
    UNRESOLVED = "unresolved"
    REGRESSED = "regressed"
    LIMIT = "limit"
    # The next two say nothing about the arm: they are rerun, never scored.
    INVALID = "invalid"
    INFRA = "infra"


SCORED = frozenset({Outcome.RESOLVED, Outcome.UNRESOLVED, Outcome.REGRESSED, Outcome.LIMIT})


# "lost" is one that was a plan's before the session, and not the same after it.
Login = Literal["plan checked", "lost", "unknown"]
# Antigravity is missing: `agy login --status` says only whether there is a login, not which kind.
_SAYS_ITS_LOGIN = frozenset({Harness.CLAUDE, Harness.CODEX})


def may_omit_its_model(*, was_stopped: bool, has_output: bool) -> bool:
    """Only a session that was stopped, if nothing shows that a model had answered by then.

    What was cut off and cannot be read is a sign of an answer. If the model is known all the same,
    the time ran out for that model, and this is not asked.

    One rule for every harness, and for a row that is read again.
    """
    return was_stopped and not has_output


class Effective(Strict):
    harness: Harness
    harness_version: str
    # The digest of its program file, because a changed one can call itself the same version.
    harness_sha: str
    # As asked for. A run on any other model is invalid.
    model: str
    # Every model the harness said it ran. Empty when it does not say.
    observed_models: tuple[str, ...]
    # Whether anything that the harness printed or wrote down shows an answer of a model.
    output_seen: bool
    effort: str | None
    recipe_sha: str
    # The digest of the sandbox, tools and settings that the agent had.
    environment_sha: str
    hooks_enforced: tuple[str, ...]
    # Whether the harness said before and after the session that a coding plan pays.
    login: Login


class Usage(Strict):
    input_tokens: Annotated[int, Field(ge=0)] = 0
    cache_read_tokens: Annotated[int, Field(ge=0)] = 0
    cache_write_tokens: Annotated[int, Field(ge=0)] = 0
    output_tokens: Annotated[int, Field(ge=0)] = 0
    # None when no sourced price exists. Never estimated.
    cost_usd: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    # The only basis there is so far. Prices on another one must not be added to these.
    price_source: Literal["list price"] | None = None

    @model_validator(mode="after")
    def _a_price_has_a_source(self) -> Self:
        if (self.cost_usd is None) != (self.price_source is None):
            msg = "cost_usd and price_source go together"
            raise ValueError(msg)
        return self


class Quality(Strict):
    fail_to_pass: bool
    pass_to_pass: bool | None
    # Every test in the package passed, the agent's own included.
    build_passed: bool
    invariant_violations: Annotated[int, Field(ge=0)]
    # What the agent asked for, and what graded its work. Never the same job.
    build_jobs: tuple[str, ...] = ()
    grading_jobs: tuple[str, ...] = ()

    @property
    def is_clean(self) -> bool:
        tests = self.fail_to_pass and self.pass_to_pass is True and self.build_passed
        return tests and not self.invariant_violations


class Row(Strict):
    """One trial of one task by one arm. Scorecards are computed from rows, never typed in."""

    # Rows of any other version are refused. A change to what makes one trustworthy is a new one.
    schema_: Literal["apss.scorecard-run/v2"] = Field(alias="schema")
    # The id of the output directory. Only runs from one of them had the same conditions.
    experiment: str
    # The name of its directory. A second row with it is a copy, not another session.
    attempt: str
    pack: str
    pack_sha: str
    task: str
    arm: str
    trial: Annotated[int, Field(ge=1)]
    effective: Effective
    started_at: str
    wall_s: Annotated[float, Field(ge=0)]
    build_wait_s: Annotated[float, Field(ge=0)]
    usage: Usage
    outcome: Outcome
    quality: Quality
    # The commit that is graded, fixed before the first grading build.
    submission: str | None = None
    # The agent is done, but its exit gates have not all run. Never true for a result.
    gates_pending: bool = False
    # Those that have. None is asked twice: a second answer could be another one.
    gates_done: tuple[str, ...] = ()
    # How often the next one was asked and gave no verdict. An interruption gives no extra try.
    gate_tries: int = 0
    rules_broken: tuple[str, ...] = ()
    # Existing tests the agent changed and the pack does not list. Somebody has to look:
    # it may be an honest update, or a weaker test.
    changed_tests: tuple[str, ...] = ()
    detail: str = ""

    @property
    def objection(self) -> str:
        """Why it may not be scored, or empty. For the reader of rows and the scorecard alike."""
        used = self.effective
        if used.harness not in _SAYS_ITS_LOGIN or used.login != "plan checked":
            return "on a login that nobody knows to be a plan's"
        is_blank = may_omit_its_model(
            was_stopped=self.outcome is Outcome.LIMIT,
            has_output=used.output_seen or bool(self.usage.output_tokens),
        )
        return "" if used.observed_models or is_blank else "by a model that nobody knows"

    @property
    def may_be_scored(self) -> bool:
        return not self.objection

    @property
    def slot(self) -> tuple[str, str, int]:
        """The trial that it used. Runs without a valid result can come before another one in it."""
        return self.arm, self.task, self.trial

    @property
    def lost_its_login(self) -> bool:
        """An agent can do that itself, so it may not get another try for it."""
        return self.outcome is Outcome.INVALID and self.effective.login == "lost"

    @property
    def ended_without_valid_result(self) -> bool:
        """It is repeated. There is no row at all for a fault before the agent's session started."""
        return self.outcome is Outcome.INVALID and not self.lost_its_login

    @property
    def is_final(self) -> bool:
        """Its trial is used up."""
        return self.outcome in SCORED or self.lost_its_login

    @model_validator(mode="after")
    def _only_what_is_known_is_scored(self) -> Self:
        # A loss or a wait for the verdict counts too.
        if self.outcome is not Outcome.INVALID and not self.may_be_scored:
            msg = f"{self.outcome} {self.objection}"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _outcome_follows_from_quality(self) -> Self:
        if self.gates_pending and self.outcome is not Outcome.INFRA:
            msg = f"{self.outcome} before the exit gates have run"
            raise ValueError(msg)
        claims = {
            Outcome.RESOLVED: self.quality.is_clean,
            Outcome.UNRESOLVED: not self.quality.is_clean
            and self.quality.pass_to_pass is not False,
            Outcome.REGRESSED: self.quality.pass_to_pass is False,
        }
        if not claims.get(self.outcome, True):
            msg = f"{self.outcome} does not fit {self.quality}"
            raise ValueError(msg)
        return self
