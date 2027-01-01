"""Let an agent build its uncommitted work without a push, a remote or a credential.

The agent's client sends only the name of an operation. The broker commits the workspace
on the real base in the runner's own checkout, and calls the build tool there.
"""

from __future__ import annotations

import contextlib
import heapq
import json
import os
import re
import threading
import time
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from syn_recipe.evals.sockets import answering, holding, install_client
from syn_recipe.evals.trees import BadFilesError, GitError, check_out, commit_tree, printable
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts
from syn_recipe.tools import InvalidCallError, ToolResult, call

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from contextlib import AbstractContextManager
    from pathlib import Path

    from syn_recipe.evals.trees import Exact
    from syn_recipe.loader import Tool
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue
    from syn_recipe.tool_files import Outbox

# Names and values that go into a call, without what the broker fills in itself.
type Inputs = tuple[tuple[str, str], ...]

_GIT_ESCAPES = {
    ord(char): f"\\{name}" for char, name in zip('\a\b\t\n\v\f\r"\\', 'abtnvfr"\\', strict=True)
}


class Door:
    """Calls start through it until it is closed. Once ``close`` has returned, none starts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._why: Exception | None = None

    def close(self, why: Exception) -> None:
        # Before the lock: who already waits for it does not start either.
        self._why = self._why or why
        with self._lock:
            # Whoever was starting has started.
            pass

    @contextlib.contextmanager
    def held(self, until: float | None = None) -> Iterator[None]:
        """TimeoutError if others are still starting at ``until``, by the monotonic clock."""
        left = -1 if until is None else max(0.0, until - time.monotonic())
        if not self._lock.acquire(timeout=left):
            raise TimeoutError
        try:
            if self._why:
                raise self._why
            yield
        finally:
            self._lock.release()


@dataclass
class Builder:
    """Runs the build tool on commits, one at a time, in a checkout only the runner uses."""

    tool: Tool
    repo: str
    checkout: Path
    # What it builds for: one trial or reference of one experiment. Every kept verdict names it.
    owner: str
    # Every job id this experiment has used, so that no build counts twice.
    used_jobs: Path
    # Raises if the recipe, and so perhaps the tool, is no longer the one of this experiment.
    unchanged: Callable[[], None]
    # Removes secrets from what the tool says.
    clean: Callable[[str], str]
    # All the variables that the tool gets.
    env: dict[str, str] = field(repr=False)
    jobs: list[str] = field(default_factory=list)
    # Builds that gave no verdict. The time they took is not the agent's fault.
    lost: int = 0
    # Requests of the runner that the tool, or its own contract, did not accept.
    refused: int = 0
    # When each build started and ended.
    times: list[tuple[float, float]] = field(default_factory=list)
    # Whether a build without a verdict keeps the commit that was sent, and the tool's word on why
    # and on what it cost. It is no proof of anything.
    says_why: bool = False
    # Held for one build at a time: they share the checkout.
    turn: threading.RLock = field(default_factory=threading.RLock)

    def build(
        self,
        operation: str,
        inputs: Inputs,
        commit: str,
        keep: Callable[[ToolResult], None] | None = None,
        door: Door | None = None,
        outbox: Outbox | None = None,
    ) -> ToolResult:
        """``keep`` stores a verdict before its job counts as used, so none can get lost."""
        with self.turn:
            started = time.monotonic()
            check_out(commit, self.checkout)
            asked = dict(inputs) | {"repo": self.repo, "sha": commit}
            # Right before it runs, and again before its verdict counts.
            self.unchanged()
            result = call(
                self.tool,
                operation,
                asked,
                cwd=self.checkout,
                env=self.env,
                starting=door.held() if door else None,
                outbox=outbox,
            )
            self.times.append((started, time.monotonic()))
            self.unchanged()
            checked = self._checked(result, commit, inputs, keep)
            # The runner chose every input, whichever side refuses them.
            is_refused = checked.outcome is ExitClass.REFUSED
            self.refused += is_refused
            self.lost += not is_refused and checked.outcome not in (ExitClass.PASS, ExitClass.FAIL)
            return checked

    def waited_until(self, moment: float) -> float:
        """Seconds of building before ``moment``. A last build can outlive the agent."""
        return sum(max(0.0, min(end, moment) - start) for start, end in self.times)

    def _used(self) -> dict[str, str]:
        """Every used job, and for which trial or reference its verdict was kept, if it was."""
        lines = self.used_jobs.read_text().splitlines() if self.used_jobs.exists() else []
        return {job: owner for job, _, owner in (line.partition(" ") for line in lines)}

    def jobs_kept_for(self, owner: str) -> set[str]:
        return {job for job, whose in self._used().items() if whose == owner}

    def mark_used(self, job: str, owner: str = "") -> None:
        """Also for a verdict that was kept just before the runner was interrupted."""
        if job not in self._used():
            with self.used_jobs.open("a") as used:
                used.write(f"{job} {owner}\n")

    def _checked(
        self,
        result: ToolResult,
        commit: str,
        inputs: Inputs,
        keep: Callable[[ToolResult], None] | None,
    ) -> ToolResult:
        """A verdict counts only if it is about this commit and comes from a job of its own."""
        job = as_text(result.data.get("job_id"))
        is_plain = bool(re.fullmatch(r"[A-Za-z0-9._-]{1,100}", job))
        if result.outcome not in (ExitClass.PASS, ExitClass.FAIL):
            # It proves nothing, not even which commit its details are about.
            checked = replace(result, data=self._kept(result, commit, "outcome", "reason", *_SPENT))
        elif problem := self._problem(result, commit, inputs, job if is_plain else ""):
            checked = replace(
                result,
                outcome=ExitClass.NO_VERDICT,
                retry=Retry.INSPECT_FIRST,
                detail=problem,
                data=self._kept(result, commit, *_SPENT),
            )
        else:
            try:
                if keep:
                    keep(result)
            except RuntimeError:
                # It cannot grade anything as it is. A better answer needs a new build too.
                self.mark_used(job)
                raise
            self.mark_used(job, self.owner if keep else "")
            self.jobs.append(job)
            return result
        if is_plain:
            # If this job answers later after all, that is not a new build.
            self.mark_used(job)
        return checked

    def _kept(self, result: ToolResult, commit: str, *keys: str) -> JsonObject:
        if not self.says_why:
            return {}
        # What was sent, whatever the tool says it got.
        sent: JsonObject = {"commit": commit}
        return sent | {key: result.data[key] for key in keys if key in result.data}

    def _problem(self, result: ToolResult, commit: str, inputs: Inputs, job: str) -> str:
        data = result.data
        packages = [value for name, value in inputs if name == "package"]
        is_other = bool(packages) and data.get("packages") != packages
        if is_other or (data.get("repo"), data.get("commit")) != (self.repo, commit):
            return "the report does not name the commit it was asked for"
        # Both spellings are in use, and a tool may pass on what its service says.
        if any(data.get(key, result.operation) != result.operation for key in ("operation", "op")):
            return "the report is about another operation"
        if not job:
            return "the report has no plain job id"
        if data.get("outcome") not in _REPORTED[result.outcome]:
            return f"the build tool says {result.outcome}, but its report does not fit that"
        if _contradicts_itself(data):
            return "the report contradicts itself about which tests passed"
        if job in self._used():
            return "the report is from an earlier job, so nothing was built"
        return ""


@dataclass(frozen=True)
class Submission:
    """How to turn the agent's workspace into a commit, and what may be done with it."""

    workspace: Path
    base: str
    leave_out: tuple[str, ...]
    inputs: Inputs
    operations: tuple[str, ...]
    is_over: threading.Event = field(default_factory=threading.Event)
    door: Door = field(default_factory=Door)
    # Where to read exactly the files to commit, if not in the workspace itself.
    copied: Callable[[], AbstractContextManager[Exact]] | None = None
    # Where this one build may leave files.
    outbox: Outbox | None = None
    # Told of the verdict of this one build as soon as it is checked, see ``Builder.build``.
    keep: Callable[[ToolResult], None] | None = None

    def end(self) -> None:
        self.door.close(RequestRefusedError("the job is over"))
        self.is_over.set()

    def files(self) -> AbstractContextManager[Path | Exact]:
        return self.copied() if self.copied else contextlib.nullcontext(self.workspace)


_LOG_TAIL = 8000
_SPENT = ("job_id", "build_secs", "crates_compiled", "place")
# What a report may say for each exit class. Anything else contradicts itself.
_REPORTED = {
    ExitClass.PASS: ("PASS",),
    ExitClass.FAIL: ("TEST_FAIL", "BUILD_FAIL", "CRASH"),
}
_COUNTS = ("passed", "failed", "ignored", "skipped", "total")
_SECRET_NAME = re.compile(r"TOKEN|KEY|SECRET|PASSW|CREDENTIAL|AUTH", re.IGNORECASE)
# What a secret looks like. A rule with groups finds what is after the first and up to the last.
_SECRET_TEXT = tuple(
    re.compile(rule, re.IGNORECASE)
    for rule in (
        r"(?<=://)[^/\s@]+(?=@)",
        # The value is only looked at: it can be the name in front of the next one.
        r"((?:bearer|basic)[ \t]+)(?=(\S+))",
        r"\b[a-z0-9_]*(?:_token|_secret|_password|_key)=\S+",
        # In the query of a URL: from the start of the name on, which is after "&" or the first "?".
        # Looked for once in each word, or a long run of "?" would be read again for each of them.
        # The value is only looked at: another URL can begin in it, right after a quote.
        r"((?<=&)|(?<![^=&\s])[^=&?\s]*\?)"
        r"[^=&\s]*(?:token|key|secret|sig|signature|password|credential)=(?=([^&\s\"']+))",
    )
)

# A name with a secret after it. What follows can be such a name again, so each is found by itself.
_SECRET_AFTER = tuple(
    (re.compile(name, re.IGNORECASE), re.compile(value))
    for name, value in (
        (r"authorization:[ \t]*", r"(\S+)(?:[ \t]+\S+)?"),
        (r"\bpassword[ \t]*[:=][ \t]*", r"(\S+)"),
        (r"-(?:key|token):[ \t]*", r"(\S+)"),
    )
)


def is_named_like_a_secret(variable: str) -> bool:
    return _SECRET_NAME.search(variable) is not None


def counts_in(data: JsonObject) -> dict[str, int]:
    """The counts that mean something here. A tool can add others, such as ``filtered_out``."""
    said = as_object(data.get("counts"))
    known = {kind: said[kind] for kind in _COUNTS if kind in said}
    return {k: n for k, n in known.items() if isinstance(n, int) and not isinstance(n, bool)}


def _is_malformed(data: JsonObject) -> bool:
    counts, tests = data.get("counts"), data.get("tests", {})
    if not (isinstance(counts, dict | None) and isinstance(data.get("failed"), list | None)):
        return True
    if not isinstance(tests, dict) or {*map(str, tests.values())} - {"ok", "failed", "ignored"}:
        return True
    numbers = counts_in(data)
    is_all_numbers = len(numbers) == len({*_COUNTS} & {*(counts or ())})
    return not is_all_numbers or any(n < 0 for n in numbers.values())


def _fits_its_outcome(data: JsonObject, numbers: dict[str, int], ended: list[JsonValue]) -> bool:
    named, how = data.get("failed"), data.get("outcome")
    if how == "PASS":
        return not (named or numbers.get("failed") or "failed" in ended)
    if how == "BUILD_FAIL":
        return not (named or ended or any(numbers.values()))
    # Without a list of tests nobody has to say which one failed.
    is_shown = "tests" not in data or "failed" in ended
    return how != "TEST_FAIL" or (is_shown and numbers.get("failed") != 0)


def _contradicts_itself(data: JsonObject) -> bool:
    """The one place for this, so the agent is told no verdict that would not count."""
    if _is_malformed(data):
        return True
    how, tests, numbers = data.get("outcome"), as_object(data.get("tests")), counts_in(data)
    names, ended = set(as_texts(data.get("failed"))), list(tests.values())
    # The list may be cut short, or use other names. But a test on it did not pass.
    is_denied = any(tests.get(name, "failed") != "failed" for name in names)
    # Only a crash leaves tests without an end.
    is_cut_short = bool(data.get("unfinished_tests")) and how != "CRASH"
    if is_denied or is_cut_short or not _fits_its_outcome(data, numbers, ended):
        return True
    # A failed test is one, also when nobody lists it.
    failures = max(len(names), how == "TEST_FAIL")
    # After a crash nobody may have counted to the end.
    is_incomplete = "tests" in data and _leaves_out_a_test(numbers, ended, failures)
    return how != "CRASH" and (is_incomplete or _is_miscounted(numbers, ended, failures))


def _completed(numbers: dict[str, int], ended: list[JsonValue], failures: int) -> dict[str, int]:
    """With every missing count that the rest of the report leaves only one value for.

    That value is negative if the counts cannot be true.
    """
    known = dict(numbers)
    if not failures and "failed" not in ended:
        known.setdefault("failed", 0)
    if ended and all(how == "ok" for how in ended):
        # An ignored test with the same name would be listed instead.
        known.setdefault("ignored", 0)
    missing = [kind for kind in _COUNTS if kind not in known]
    if len(missing) == 1 and "total" in known:
        known[missing[0]] = 2 * known["total"] - sum(known.values())
    return known


def _at_least(numbers: dict[str, int], ended: list[JsonValue], failures: int) -> dict[str, int]:
    """How many tests ended in each way, from the counts, the names and the list of failures."""
    listed = {
        "passed": ended.count("ok"),
        "failed": max(ended.count("failed"), failures),
        "ignored": ended.count("ignored"),
    }
    return {kind: max(n, numbers.get(kind, 0)) for kind, n in listed.items()}


def tests_counted(numbers: dict[str, int], ended: list[JsonValue], failures: int) -> int:
    """At least so many ran. If nothing says how many were skipped, none were."""
    known = _completed(numbers, ended, failures)
    by_result = sum(_at_least(known, ended, failures).values())
    return max(by_result, known.get("total", 0) - known.get("skipped", 0))


def _leaves_out_a_test(numbers: dict[str, int], ended: list[JsonValue], failures: int) -> bool:
    """Of two tests with one name the worse result is listed: failed, then ignored, then ok."""
    ran = tests_counted(numbers, ended, failures)
    is_ignored_listed = "ignored" in ended or "failed" in ended
    return (ran > 0 and not ended) or (numbers.get("ignored", 0) > 0 and not is_ignored_listed)


def _is_miscounted(numbers: dict[str, int], ended: list[JsonValue], failures: int) -> bool:
    """Two tests with one name are listed once, so more can be counted than listed, not fewer."""
    known, least = _completed(numbers, ended, failures), _at_least(numbers, ended, failures)
    total = sum(least.values()) + known.get("skipped", 0)
    if len(known) == len(_COUNTS) and known["total"] != sum(known.values()) - known["total"]:
        return True
    return (
        min(known.values(), default=0) < 0
        or known.get("total", total) < total
        or any(known.get(kind, n) < n for kind, n in least.items())
    )


def _spellings(value: str) -> set[str]:
    """How a value looks as it is, inside JSON, and in a name that git puts between quotes."""
    in_git = "".join(
        _GIT_ESCAPES.get(byte) or (chr(byte) if 32 <= byte < 127 else f"\\{byte:03o}")
        for byte in value.encode("utf-8", "surrogateescape")
    )
    in_json = (json.dumps(value, ensure_ascii=is_ascii)[1:-1] for is_ascii in (True, False))
    return {printable(spelled) for spelled in (value, in_git, *in_json)}


def clean(text: str, secret_names: tuple[str, ...]) -> str:
    """Without the runner's own secrets and what looks like one. A second line of defence."""
    return without(own_secrets(secret_names), text)


def own_secrets(secret_names: tuple[str, ...]) -> set[str]:
    return {
        spelled
        for name, value in os.environ.items()
        if len(value) >= 4 and (name in secret_names or _SECRET_NAME.search(name))
        for spelled in _spellings(value)
    }


def without(values: set[str], text: str) -> str:
    """``clean`` for many texts: the runner's secrets are looked up only once."""
    text = printable(text)
    text = _cut(text, [_places(text, value) for value in values])
    # Each rule by itself: what one removes can be how another one finds a secret.
    found = [_matches(text, rule) for rule in _SECRET_TEXT]
    return _cut(text, found + [_named(text, *rule) for rule in _SECRET_AFTER])


def _matches(text: str, rule: re.Pattern[str]) -> Iterator[tuple[int, int]]:
    for match in rule.finditer(text):
        yield match.end(1) if rule.groups else match.start(), match.end(rule.groups)


def _named(text: str, name: re.Pattern[str], value: re.Pattern[str]) -> Iterator[tuple[int, int]]:
    word = stop = 0
    for match in name.finditer(text):
        # Names in one word have the same end. It is looked for once, as there can be a million.
        if match.end() >= word:
            follows = value.match(text, match.end())
            if follows is None:
                continue
            word, stop = follows.end(1), follows.end()
        yield match.start(), stop


def _places(text: str, value: str) -> Iterator[tuple[int, int]]:
    """Where it is, with one span for all that overlap: it can begin again at every character."""
    start = text.find(value)
    while start >= 0:
        stop = start + len(value)
        last = start
        while (last := text.find(value, last + 1, stop + len(value) - 1)) >= 0:
            stop = last + len(value)
        yield start, stop
        start = text.find(value, stop)


def _cut(text: str, found: list[Iterator[tuple[int, int]]]) -> str:
    """All places are of the original: removing one must not hide a part of another.

    Each iterator is in order and they are read together, since there can be a million places.
    """
    pieces, end = [], 0
    for start, stop in heapq.merge(*found):
        if start > end or not pieces:
            pieces += [text[end:start], "[removed]"]
        end = max(end, stop)
    return "".join((*pieces, text[end:]))


def for_the_agent(data: JsonObject, clean: Callable[[str], str]) -> JsonObject:
    """What a build says about the agent's code. Anything else in the reply is the runner's."""
    counts, failed = data.get("counts"), data.get("failed")
    return {
        "outcome": clean(as_text(data.get("outcome"))),
        "reason": clean(as_text(data.get("reason"))),
        "counts": {k: n for k in _COUNTS if isinstance(n := counts.get(k), int)}
        if isinstance(counts, dict)
        else {},
        "failed": [clean(name) for name in failed if isinstance(name, str)]
        if isinstance(failed, list)
        else [],
        # Cleaned first: a cut through a secret would hide it from the patterns.
        "log_tail": clean(as_text(data.get("log_tail")))[-_LOG_TAIL:],
    }


@contextlib.contextmanager
def serve(
    builder: Builder, submission: Submission, client_dir: Path, python: str
) -> Iterator[Path]:
    """Accept builds until the block ends. Yields the client the agent runs.

    On a socket beside the client, not a port: whoever sees that directory may build, and in
    the sandbox that is the agent of this trial alone.
    """
    client_dir.mkdir(parents=True, exist_ok=True)
    with holding(client_dir) as here:
        install_client(here, "build", python)
        # Its end waits for a build that is still running: it uses the checkout.
        with answering(here, "build.sock", lambda request: _answer(builder, submission, request)):
            try:
                yield client_dir / "build"
            finally:
                submission.end()


class RequestRefusedError(ValueError):
    """Nothing was built. The message is for the agent."""


def build_workspace(builder: Builder, submission: Submission, operation: str) -> ToolResult:
    """Commit the agent's files as they are now, and build that commit."""
    try:
        with submission.files() as source:
            commit = commit_tree(
                builder.checkout,
                submission.base,
                source,
                leave_out=submission.leave_out,
            )
        with builder.turn:
            if submission.is_over.is_set():
                # Without the door too, this saves a checkout.
                msg = "the trial is over"
                raise RequestRefusedError(msg)
            return builder.build(
                operation,
                submission.inputs,
                commit,
                keep=submission.keep,
                door=submission.door,
                outbox=submission.outbox,
            )
    except BadFilesError as err:
        raise RequestRefusedError(builder.clean(str(err))) from err
    except InvalidCallError as err:
        # The runner chose every input, so this is not the agent's loss.
        builder.refused += 1
        msg = "the build tool did not accept the runner's request"
        raise RequestRefusedError(msg) from err
    except GitError as err:
        # Git's words can name the runner's paths.
        msg = "these files cannot be submitted"
        raise RequestRefusedError(msg) from err


def _answer(
    builder: Builder, submission: Submission, request: JsonObject
) -> tuple[int, JsonObject]:
    operation = as_text(request.get("operation"))
    if operation not in submission.operations:
        return 400, {"error": f"use one of: {', '.join(submission.operations)}"}
    try:
        result = build_workspace(builder, submission, operation)
    except RequestRefusedError as err:
        return 400, {"error": str(err)}
    answer: JsonObject = {"verdict": result.outcome, "detail": builder.clean(result.detail)}
    return 200, answer | for_the_agent(result.data, builder.clean)
