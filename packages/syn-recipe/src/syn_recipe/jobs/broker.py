"""Answer one job's requests for its tools. Whoever sees the socket is that job (ADR-082, D1)."""

from __future__ import annotations

import contextlib
import json
import math
import shlex
import tempfile
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import (
    RequestRefusedError,
    build_workspace,
    clean,
    for_the_agent,
    own_secrets,
    without,
)
from syn_recipe.evals.sockets import LONGEST_REQUEST, answering, install_client
from syn_recipe.http_inputs import HttpBoolean, HttpInteger
from syn_recipe.http_manifest import HttpContract, HttpOperation
from syn_recipe.jobs.files import Files, Returned
from syn_recipe.jobs.http_call import CONNECTORS, Attempt, call_http
from syn_recipe.jobs.record_line import encoded, shortened, within_budget
from syn_recipe.jobs.registry import BOUND
from syn_recipe.manifest import ExitClass, Retry, ToolInput
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts
from syn_recipe.tools import ToolResult, call

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from syn_recipe.evals.broker import Builder, Submission
    from syn_recipe.evals.sockets import Attachment
    from syn_recipe.http_inputs import HttpInput
    from syn_recipe.jobs.registry import Grant
    from syn_recipe.manifest import Operation
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue
    from syn_recipe.tool_files import Outbox

# What a build says about its result, by the name on record. Where the operator let it run and what
# it cost is not for the agent.
_TOLD = {
    "build_job": "job_id",
    "build_secs": "build_secs",
    "crates_compiled": "crates_compiled",
    "place": "place",
}
# An answer that is nested deeper than this is cut there.
_DEEPEST = 32
# And after so many values. The end of the job waits until an answer has been cleaned.
_MOST_VALUES = 50_000
_CUT = "[cut: too many values]"
_NO_SUCH_FILE = "no call of this job returned that file, or it is not the same any more"
_NOT_COLLECTED = Returned(refused="the broker failed")
_NOT_STARTED = Returned(refused="the tool did not run")


def _accepts(kind: ToolInput | HttpInput, value: JsonValue) -> bool:
    if isinstance(kind, ToolInput):
        text = as_text(value)
        # Whatever the pattern says: no program can be given half a character or a null.
        return text.isprintable() and kind.accepts(text)
    return kind.accepts(value)


def _free(operation: Operation | HttpOperation) -> dict[str, ToolInput | HttpInput]:
    """The inputs that the agent chooses."""
    bound = frozenset[str]() if isinstance(operation, HttpOperation) else BOUND
    return {name: i for name, i in operation.input.properties.items() if name not in bound}


def _how_to_say(name: str, kind: ToolInput | HttpInput) -> str:
    """For the list of what an operation takes. Text needs no more than its name."""
    if isinstance(kind, HttpInteger):
        return f"{name}:=NUMBER"
    return f"{name}:=true|false" if isinstance(kind, HttpBoolean) else name


def _worst(how: JsonValue) -> int:
    return {"ok": 0, "ignored": 1}.get(as_text(how), 2)


def _tests_in(data: JsonObject, clean: Callable[[str], str]) -> JsonObject:
    """How each test ended, if the operation lists that."""
    listed: JsonObject = {}
    if "tests" in data:
        # Two names can be the same once they are clean. Then the worse result is shown.
        ended = sorted(as_object(data["tests"]).items(), key=lambda test: _worst(test[1]))
        listed["tests"] = {clean(name): as_text(how) for name, how in ended}
    if "unfinished_tests" in data:
        listed["unfinished_tests"] = [clean(name) for name in as_texts(data["unfinished_tests"])]
    return listed


def _files_in(returned: Returned | None) -> JsonObject:
    """The same for the agent and the record. Nothing for a tool that returns no files."""
    return {"returned_files": returned.as_json()} if returned else {}


def _withheld(returned: Returned | None) -> Returned | None:
    """After all none, for a tool that may return files."""
    return _NOT_COLLECTED if returned else None


@dataclass
class _Cleaning:
    """An answer of any shape, without what looks like a secret, and not more than can be read."""

    clean: Callable[[str], str]
    left: int = _MOST_VALUES

    def of(self, value: JsonValue, depth: int = 0) -> JsonValue:
        self.left -= 1
        if isinstance(value, str):
            return self.clean(value)
        if isinstance(value, float) and not math.isfinite(value):
            # 1e400 is one for Python, and JSON has no way to write it.
            return self.clean(str(value))
        if not isinstance(value, dict | list):
            # A secret can be a number, or a word like false. Anything else stays what it is.
            plain = json.dumps(value)
            shown = self.clean(plain)
            return value if shown == plain else shown
        if depth == _DEEPEST:
            return "[nested too deep]"
        return self._list(value, depth) if isinstance(value, list) else self._dict(value, depth)

    def _list(self, value: list[JsonValue], depth: int) -> JsonValue:
        kept: list[JsonValue] = []
        for item in value:
            if self.left <= 0:
                kept.append(_CUT)
                break
            kept.append(self.of(item, depth + 1))
        return kept

    def _dict(self, value: JsonObject, depth: int) -> JsonValue:
        kept: JsonObject = {}
        times: dict[str, int] = {}

        def free(plain: str) -> str:
            """Two names can be the same once they are clean. Both are shown."""
            shown = plain
            while shown in kept:
                times[plain] = times.get(plain, 1) + 1
                shown = f"{plain} ({times[plain]})"
            return shown

        for name, item in value.items():
            if self.left <= 0:
                kept[free(_CUT)] = None
                break
            shown = free(self.clean(name))
            kept[shown] = self.of(item, depth + 1)
        return kept


@dataclass(frozen=True)
class Ask:
    """What an agent wants. Anything can be in it."""

    ref: str
    operation: str
    # As text, for a program. What is no text is empty here, and so refused.
    inputs: tuple[tuple[str, str], ...]
    # As they came, for a request: there a number is not the same as its digits.
    values: JsonObject = field(default_factory=dict)
    # False if there was something else than an object. That is not the same as no inputs.
    has_inputs: bool = True

    @classmethod
    def read(cls, request: JsonObject) -> Ask:
        given = request.get("inputs", {})
        values = as_object(given)
        inputs = values.items()
        return cls(
            as_text(request.get("tool")),
            as_text(request.get("operation")),
            tuple((name, as_text(value)) for name, value in inputs),
            values,
            isinstance(given, dict),
        )

    def in_words(self) -> str:
        """For the list of what passed, quoted as in a shell. A lone package needs no name."""
        inputs = dict(self.inputs)
        if [*inputs] == ["package"]:
            said = [inputs["package"]]
        else:
            said = [f"{name}={value}" for name, value in sorted(inputs.items())]
        return shlex.join((self.ref, self.operation, *said))


@dataclass(frozen=True)
class Showing:
    """A call that may have returned files, and the commit that it was about, if any."""

    ask: Ask
    outcome: ExitClass
    commit: str
    returned: Returned


@dataclass
class Desk:
    """One job's tools and the record of their use."""

    job: str
    grants: Mapping[str, Grant]
    # One for each tool that builds the workspace, all with the same checkout and turn.
    builders: Mapping[str, Builder]
    submission: Submission
    # One line of JSON for each call (D5).
    record: Path
    # Commits that passed, and what each passed.
    passed: dict[str, list[str]] = field(default_factory=dict)
    # A tool and its operation that only show a commit. A pass says that there are pictures, and not
    # that they are good.
    only_shows: tuple[str, str] = ("", "")
    showings: list[Showing] = field(default_factory=list)
    # What a tool that returns files has found broken, and in which commit. Kept as soon as that
    # is checked: whatever goes wrong with its files or its record afterwards, this stays. It can
    # only count against the job.
    failures: list[tuple[Ask, str]] = field(default_factory=list)
    # Digests of the files that were sent to the agent's client, to the last byte.
    handed_over: set[str] = field(default_factory=set)
    # Why the job cannot be trusted any more, if something of the operator's changed.
    broken: Exception | None = None
    # The socket on which the connectors listen that only a broker reaches.
    connectors: Path = CONNECTORS
    # What the tools returned besides their answers.
    files: Files = field(init=False)
    _writing: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
        self.files = Files(self.record.parent / "files")
        for builder in self.builders.values():
            builder.unchanged = partial(self._still_good, builder.unchanged)

    def _stop(self, err: Exception) -> None:
        # The door first: whoever sees that the job is broken must not find it open.
        self.submission.door.close(err)
        self.broken = self.broken or err

    def _still_good(self, check: Callable[[], None]) -> None:
        """The last thing before a tool runs, and again before its answer counts."""
        try:
            check()
        except Exception as err:
            # At once, and not when this call has cleaned up: others wait to start.
            self._stop(err)
            raise
        # Another call may have found something during this check.
        if self.broken:
            raise self.broken

    def answer(self, request: JsonObject) -> tuple[int, JsonObject | Attachment]:
        # Before anything else: all that follows counts.
        attempt = Attempt(time.monotonic())
        if not request:
            return 200, {"tools": self._menu()}
        if found := self._file(request):
            return 200, found
        ask = Ask.read(request)
        problem = _NO_SUCH_FILE if "file" in request else self._problem(ask)
        result, returned = (
            self._turned_away(ask, problem) if problem else self._with_files(ask, attempt)
        )
        asked = self._kept(ask, is_accepted=not problem, is_sent=attempt.is_sent)
        try:
            seconds = time.monotonic() - attempt.started
            result = self._write(asked | _files_in(returned), result, seconds)
        except OSError as err:
            # A verdict that is not on record does not count.
            self._stop(err)
            result, returned = self._failed(ask), _withheld(returned)
        if returned:
            self.files.offer(returned)
        self._remember(ask, result, returned)
        return 200, self._shown(ask.ref, result) | _files_in(returned)

    def _keep(self, ask: Ask, result: ToolResult) -> None:
        """Also if the record has no room for the verdict later: this is of what the tool said."""
        if result.outcome is ExitClass.FAIL:
            self.failures.append((ask, as_text(result.data.get("commit"))))

    def _remember(self, ask: Ask, result: ToolResult, returned: Returned | None) -> None:
        """What counts at the end of the job, for the commit that it is about."""
        commit = as_text(result.data.get("commit")) if ask.ref in self.builders else ""
        if returned:
            self.showings.append(Showing(ask, result.outcome, commit, returned))
        is_proof = ask.ref in self.builders and (ask.ref, ask.operation) != self.only_shows
        if result.outcome is ExitClass.PASS and is_proof:
            self.passed.setdefault(commit, []).append(ask.in_words())

    def _file(self, request: JsonObject) -> Attachment | None:
        """Bytes that a call of this job returned. Not on record, as the call itself names them."""
        if self.broken or {*request} != {"file"}:
            return None
        digest = as_text(request["file"])
        found = self.files.find(digest)
        return found and replace(found, sent=partial(self.handed_over.add, digest))

    def _kept(self, ask: Ask, *, is_accepted: bool, is_sent: bool) -> JsonObject:
        """What goes on record of a request, whatever became of it. Nothing else decides that."""
        grant = self.grants.get(ask.ref)
        if grant and isinstance(grant.contract, HttpContract):
            # A name that the contract does not have is only the agent's text.
            is_known = any(o.name == ask.operation for o in grant.contract.operations)
            kept: JsonObject = {"tool": ask.ref}
            if is_known:
                kept["operation"] = ask.operation
            if is_sent:
                # Whoever has to look what became of it needs them.
                kept["inputs"] = ask.values
            return kept
        if not is_accepted:
            # Such a request may hold anything the agent likes, so it is only counted.
            return {}
        return {"tool": ask.ref, "operation": ask.operation, "inputs": {**dict(ask.inputs)}}

    def _menu(self) -> JsonObject:
        menu: JsonObject = {}
        for ref, grant in self.grants.items():
            operations: JsonObject = {}
            for op in grant.operations:
                free = sorted(_free(op).items())
                takes: list[JsonValue] = [_how_to_say(name, kind) for name, kind in free]
                about: JsonObject = {"takes": takes, "about": op.description}
                if grant.returns_files(op.name):
                    about["returns_files"] = True
                operations[op.name] = about
            menu[ref] = operations
        return menu

    def _problem(self, ask: Ask) -> str:
        """In the operator's words alone: nothing the agent wrote is repeated."""
        grant = self.grants.get(ask.ref)
        if grant is None:
            return f"this job has these tools: {', '.join(sorted(self.grants))}"
        operation = next((o for o in grant.contract.operations if o.name == ask.operation), None)
        if operation is None:
            return f"{ask.ref} can: {', '.join(op.name for op in grant.operations)}"
        if grant.withholds(operation):
            return (
                f"{operation.name} is {operation.effects.value}, which the operator does not allow"
            )
        return self._misfit(operation, ask)

    def _misfit(self, operation: Operation | HttpOperation, ask: Ask) -> str:
        name, free = operation.name, _free(operation)
        if not ask.has_inputs:
            return f"{name}: inputs has to be a JSON object"
        if {*ask.values} != set(free):
            takes = [_how_to_say(n, free[n]) for n in sorted(free)]
            return f"{name} takes exactly: {', '.join(takes) or 'nothing'}"
        return self._bad_value(operation, ask) or self._bad_request(operation, ask)

    def _bad_value(self, operation: Operation | HttpOperation, ask: Ask) -> str:
        """An input that is not what the contract says about it."""
        free = _free(operation)
        bad = [n for n, v in ask.values.items() if not _accepts(free[n], v)]
        if bad:
            how = _how_to_say(bad[0], free[bad[0]])
            hint = "" if how == bad[0] else f": write {how}"
            return f"{operation.name} does not accept that {bad[0]}{hint}"
        return ""

    def _bad_request(self, operation: Operation | HttpOperation, ask: Ask) -> str:
        """Inputs that are fine by themselves, and cannot be used like this."""
        if isinstance(operation, HttpOperation):
            part = operation.misfit_in_path(ask.values)
            if part:
                why = "is a part of a path: it may not be . or .. or have a /, a \\ or a % in it"
                return f"{part} {why}"
            # Free text has a limit of its own. Its name counts here.
            inputs = ask.values | dict.fromkeys(operation.free_texts, "")
        else:
            inputs = {**dict(ask.inputs)}
        # The socket may take more than this for the sake of free text, and JSON without escapes is
        # shorter there than on record.
        is_long = len(json.dumps(inputs)) > LONGEST_REQUEST
        return f"{operation.name} does not accept that much" if is_long else ""

    def _longest_request(self) -> int:
        """Room for the free text that an operation of this job takes, however it is escaped."""
        texts = (
            operation.most_text_bytes
            for grant in self.grants.values()
            if isinstance(grant.contract, HttpContract)
            for operation in grant.contract.operations
        )
        return LONGEST_REQUEST + max(texts, default=0)

    def _refused(self, ask: Ask, why: str) -> ToolResult:
        grant = self.grants.get(ask.ref)
        contract = f"{grant.contract.id}@{grant.contract.version}" if grant else ""
        retry = Retry.AFTER_FIX_OF_REQUEST
        return ToolResult(contract, ask.operation, ExitClass.REFUSED, retry, None, why, {})

    def _turned_away(self, ask: Ask, problem: str) -> tuple[ToolResult, Returned | None]:
        """The outcome of an operation that returns files is always there. Others have none, and
        neither has a request for a file, which is no call."""
        grant = self.grants.get(ask.ref)
        has_one = grant and grant.returns_files(ask.operation) and problem != _NO_SUCH_FILE
        return self._refused(ask, problem), _NOT_STARTED if has_one else None

    def _with_files(self, ask: Ask, attempt: Attempt) -> tuple[ToolResult, Returned | None]:
        """Also what the tool left, if both its contract and its registration allow files."""
        if not self.grants[ask.ref].returns_files(ask.operation):
            return self._carry_out(ask, attempt), None
        try:
            with self.files.receiving() as drop:
                result = self._carry_out(ask, attempt, drop.outbox)
                return result, _NOT_COLLECTED if self.broken else drop.taken()
        except Exception as err:
            self._stop(err)
            return self._failed(ask), _NOT_COLLECTED

    def _carry_out(self, ask: Ask, attempt: Attempt, outbox: Outbox | None = None) -> ToolResult:
        if self.broken:
            # What the operator installed cannot be trusted any more, and that is not only one tool.
            return self._failed(ask)
        try:
            if ask.ref not in self.builders:
                return self._call(ask, attempt, outbox)
            keep = partial(self._keep, ask) if outbox else None
            submission = replace(self.submission, inputs=ask.inputs, outbox=outbox, keep=keep)
            return build_workspace(self.builders[ask.ref], submission, ask.operation)
        except RequestRefusedError as err:
            return self._refused(ask, str(err))
        except Exception as err:
            self._stop(err)
            return self._failed(ask)

    def _call(self, ask: Ask, attempt: Attempt, outbox: Outbox | None) -> ToolResult:
        """Run a tool that has nothing to do with the workspace, in an empty directory."""
        grant = self.grants[ask.ref]
        if isinstance(grant.contract, HttpContract):
            return self._request(grant, grant.contract, ask, attempt)
        # Whoever the tool left behind may still write there. That must not end the job.
        with tempfile.TemporaryDirectory(
            prefix="call-", dir=self.record.parent, ignore_cleanup_errors=True
        ) as empty:
            self._still_good(grant.check)
            result = call(
                grant.tool,
                ask.operation,
                dict(ask.inputs),
                cwd=Path(empty),
                env=grant.env(),
                starting=self.submission.door.held(),
                outbox=outbox,
            )
            self._still_good(grant.check)
        return result

    def _request(
        self, grant: Grant, contract: HttpContract, ask: Ask, attempt: Attempt
    ) -> ToolResult:
        """Send what the operator's description says. No program runs, so it needs no directory."""
        self._still_good(grant.check)
        door = self.submission.door.held
        result = call_http(contract, ask.operation, ask.values, self.connectors, door, attempt)
        self._still_good(grant.check)
        return result

    def _failed(self, ask: Ask) -> ToolResult:
        """The operator's side failed. The job is stopped for it, and the agent told nothing."""
        said = self._refused(ask, "the broker failed")
        return replace(said, outcome=ExitClass.UNKNOWN, retry=Retry.INSPECT_FIRST)

    def _shown(self, ref: str, result: ToolResult) -> JsonObject:
        builder = self.builders.get(ref)
        if builder is None or not result.data:
            data = _Cleaning(partial(without, own_secrets(()))).of(result.data)
        else:
            data = for_the_agent(result.data, builder.clean)
            data |= _tests_in(result.data, builder.clean)
        return result.as_json() | {"detail": clean(result.detail, ()), "data": data}

    def _write(self, asked: JsonObject, result: ToolResult, seconds: float) -> ToolResult:
        """Every line of the record comes from here. Gives back what the call is now worth."""
        # Another kind of tool may use the same names for something else.
        is_build = asked.get("tool") in self.builders
        told = {name: result.data.get(key) if is_build else None for name, key in _TOLD.items()}
        if not is_build:
            del told["place"]
        # Decided once, before anything is written. Only this changes what a call is worth.
        left_out = [] if within_budget(told) else [*told]
        if left_out:
            told = dict.fromkeys(told)
            result = self._not_known(result)
        raw = encoded(self._line(asked, result, seconds) | told, left_out)
        with self._writing, self.record.open("ab") as record:
            record.write(raw + b"\n")
        return result

    def _not_known(self, result: ToolResult) -> ToolResult:
        """A verdict of a build whose evidence cannot be recorded is none."""
        if result.outcome not in (ExitClass.PASS, ExitClass.FAIL):
            return result
        return replace(
            result,
            outcome=ExitClass.UNKNOWN,
            retry=Retry.INSPECT_FIRST,
            detail="what the tool said about its result does not fit in the record",
            # Without its PASS, which does not count.
            data={"commit": result.data.get("commit")},
        )

    def _line(self, asked: JsonObject, result: ToolResult, seconds: float) -> JsonObject:
        """What the broker itself knows of a call."""
        is_build = asked.get("tool") in self.builders
        line: JsonObject = {
            "schema": "syn137.tool-call/v1",
            "job": self.job,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "contract": result.contract,
            "outcome": result.outcome.value,
            # Why something is refused can name a file, and so say whatever the agent likes.
            "detail": "" if result.outcome is ExitClass.REFUSED else shortened(result.detail),
            "seconds": round(seconds, 1),
            # The one that was sent: a report about another one is no verdict.
            "commit": result.data.get("commit") if is_build else None,
        }
        line |= asked
        grant = self.grants.get(as_text(asked.get("tool")))
        if grant and isinstance(grant.contract, HttpContract):
            line["status"] = result.status
        return line

    @contextlib.contextmanager
    def open(self, place: int, python: str) -> Iterator[None]:
        """Answer until the block ends, for whoever runs ``tool`` in this directory."""
        install_client(place, "tool", python)
        with answering(place, "tool.sock", self.answer, self._longest_request()):
            try:
                yield
            finally:
                self.submission.end()
