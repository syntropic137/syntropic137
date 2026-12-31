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
from syn_recipe.jobs.http_call import CONNECTORS, Attempt, call_http
from syn_recipe.jobs.registry import BOUND
from syn_recipe.manifest import ExitClass, Retry, ToolInput
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts
from syn_recipe.tools import ToolResult, call

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping

    from syn_recipe.evals.broker import Builder, Submission
    from syn_recipe.http_inputs import HttpInput
    from syn_recipe.jobs.registry import Grant
    from syn_recipe.manifest import Operation
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# What a build says about its own cost. For the record, not for the agent.
_COST = ("build_secs", "crates_compiled")
# An answer that is nested deeper than this is cut there.
_DEEPEST = 32
# And after so many values. The end of the job waits until an answer has been cleaned.
_MOST_VALUES = 50_000
_CUT = "[cut: too many values]"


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
    # Why the job cannot be trusted any more, if something of the operator's changed.
    broken: Exception | None = None
    # The socket on which the connectors listen that only a broker reaches.
    connectors: Path = CONNECTORS
    _writing: threading.Lock = field(default_factory=threading.Lock)

    def __post_init__(self) -> None:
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

    def answer(self, request: JsonObject) -> tuple[int, JsonObject]:
        # Before anything else: all that follows counts.
        attempt = Attempt(time.monotonic())
        if not request:
            return 200, {"tools": self._menu()}
        ask = Ask.read(request)
        problem = self._problem(ask)
        result = self._refused(ask, problem) if problem else self._carry_out(ask, attempt)
        asked = self._kept(ask, is_accepted=not problem, is_sent=attempt.is_sent)
        try:
            self._write(asked, result, time.monotonic() - attempt.started)
        except OSError as err:
            # A verdict that is not on record does not count.
            self._stop(err)
            result = self._failed(ask)
        if result.outcome is ExitClass.PASS and ask.ref in self.builders:
            about = ask.in_words()
            self.passed.setdefault(as_text(result.data.get("commit")), []).append(about)
        return 200, self._shown(ask.ref, result)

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
                operations[op.name] = {"takes": takes, "about": op.description}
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
            why = "is a part of a path: it may not be . or .. or have a /, a \\ or a % in it"
            return f"{part} {why}" if part else ""
        # The socket may take more than this for the sake of another tool.
        is_long = len(json.dumps(dict(ask.inputs))) > LONGEST_REQUEST
        return f"{operation.name} does not accept that much" if is_long else ""

    def _longest_request(self) -> int:
        """Room for the free text that an operation of this job takes, however it is escaped."""
        texts = (
            sum(kind.most_bytes for kind in operation.input.properties.values())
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

    def _carry_out(self, ask: Ask, attempt: Attempt) -> ToolResult:
        if self.broken:
            # What the operator installed cannot be trusted any more, and that is not only one tool.
            return self._failed(ask)
        try:
            if ask.ref not in self.builders:
                return self._call(ask, attempt)
            submission = replace(self.submission, inputs=ask.inputs)
            return build_workspace(self.builders[ask.ref], submission, ask.operation)
        except RequestRefusedError as err:
            return self._refused(ask, str(err))
        except Exception as err:
            self._stop(err)
            return self._failed(ask)

    def _call(self, ask: Ask, attempt: Attempt) -> ToolResult:
        """Run a tool that has nothing to do with the workspace, in an empty directory."""
        grant = self.grants[ask.ref]
        if isinstance(grant.contract, HttpContract):
            return self._request(grant, grant.contract, ask, attempt)
        with tempfile.TemporaryDirectory(prefix="call-", dir=self.record.parent) as empty:
            self._still_good(grant.check)
            result = call(
                grant.tool,
                ask.operation,
                dict(ask.inputs),
                cwd=Path(empty),
                env=grant.env(),
                starting=self.submission.door.held(),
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

    def _write(self, asked: JsonObject, result: ToolResult, seconds: float) -> None:
        # Another kind of tool may use the same names for something else.
        said = result.data if asked.get("tool") in self.builders else {}
        line: JsonObject = {
            "schema": "syn137.tool-call/v1",
            "job": self.job,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "contract": result.contract,
            "outcome": result.outcome.value,
            # Why something is refused can name a file, and so say whatever the agent likes.
            "detail": "" if result.outcome is ExitClass.REFUSED else result.detail,
            "seconds": round(seconds, 1),
            "commit": said.get("commit"),
            "build_job": said.get("job_id"),
        }
        line |= asked | {key: said.get(key) for key in _COST}
        grant = self.grants.get(as_text(asked.get("tool")))
        if grant and isinstance(grant.contract, HttpContract):
            line["status"] = result.status
        with self._writing, self.record.open("a") as record:
            record.write(json.dumps(line) + "\n")

    @contextlib.contextmanager
    def open(self, place: int, python: str) -> Iterator[None]:
        """Answer until the block ends, for whoever runs ``tool`` in this directory."""
        install_client(place, "tool", python)
        with answering(place, "tool.sock", self.answer, self._longest_request()):
            try:
                yield
            finally:
                self.submission.end()
