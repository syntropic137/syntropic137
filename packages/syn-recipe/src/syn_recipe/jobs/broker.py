"""Answer one job's requests for its tools. Whoever sees the socket is that job (ADR-082, D1)."""

from __future__ import annotations

import contextlib
import json
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from syn_recipe.evals.broker import RequestRefusedError, build_workspace, for_the_agent
from syn_recipe.evals.sockets import answering, install_client
from syn_recipe.jobs.registry import BOUND
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts
from syn_recipe.tools import ToolResult

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from pathlib import Path

    from syn_recipe.evals.broker import Builder, Submission
    from syn_recipe.jobs.registry import Grant
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# What a build says about its own cost. For the record, not for the agent.
_COST = ("build_secs", "crates_compiled")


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


@dataclass(frozen=True)
class Ask:
    """What an agent wants. Anything can be in it."""

    ref: str
    operation: str
    inputs: tuple[tuple[str, str], ...]

    @classmethod
    def read(cls, request: JsonObject) -> Ask:
        inputs = as_object(request.get("inputs")).items()
        return cls(
            as_text(request.get("tool")),
            as_text(request.get("operation")),
            tuple((name, as_text(value)) for name, value in inputs),
        )


@dataclass
class Desk:
    """One job's tools and the record of their use."""

    job: str
    grants: Mapping[str, Grant]
    # One for each tool, all with the same checkout and turn.
    builders: Mapping[str, Builder]
    submission: Submission
    # One line of JSON for each call (D5).
    record: Path
    # Commits that passed, and what each passed.
    passed: dict[str, list[str]] = field(default_factory=dict)
    # Why the job cannot be trusted any more, if something of the operator's changed.
    broken: Exception | None = None
    _writing: threading.Lock = field(default_factory=threading.Lock)

    def answer(self, request: JsonObject) -> tuple[int, JsonObject]:
        if not request:
            return 200, {"tools": self._menu()}
        ask = Ask.read(request)
        started = time.monotonic()
        if problem := self._problem(ask):
            result = self._refused(ask, problem)
            # Such a request may hold anything the agent likes, so it is only counted.
            asked: JsonObject = {}
        else:
            result = self._build(ask)
            asked = {"tool": ask.ref, "operation": ask.operation, "inputs": dict(ask.inputs)}
        try:
            self._write(asked, result, time.monotonic() - started)
        except OSError as err:
            # A verdict that is not on record does not count.
            self.broken = err
            result = self._failed(ask)
        if result.outcome is ExitClass.PASS:
            about = f"{ask.ref} {ask.operation} {dict(ask.inputs)['package']}"
            self.passed.setdefault(as_text(result.data.get("commit")), []).append(about)
        return 200, self._shown(ask.ref, result)

    def _menu(self) -> JsonObject:
        menu: JsonObject = {}
        for ref, grant in self.grants.items():
            operations: JsonObject = {}
            for op in grant.contract.operations:
                takes: list[JsonValue] = [*sorted({*op.input.properties} - BOUND)]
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
            return f"{ask.ref} can: {', '.join(op.name for op in grant.contract.operations)}"
        free = {name: i for name, i in operation.input.properties.items() if name not in BOUND}
        if {name for name, _ in ask.inputs} != set(free):
            return f"{operation.name} takes exactly: {', '.join(sorted(free))}"
        # Whatever the pattern says: no program can be given half a character or a null.
        bad = [n for n, v in ask.inputs if not (v.isprintable() and free[n].accepts(v))]
        return f"{operation.name} does not accept that {bad[0]}" if bad else ""

    def _refused(self, ask: Ask, why: str) -> ToolResult:
        grant = self.grants.get(ask.ref)
        contract = f"{grant.contract.id}@{grant.contract.version}" if grant else ""
        retry = Retry.AFTER_FIX_OF_REQUEST
        return ToolResult(contract, ask.operation, ExitClass.REFUSED, retry, None, why, {})

    def _build(self, ask: Ask) -> ToolResult:
        submission = replace(self.submission, package=dict(ask.inputs)["package"])
        try:
            return build_workspace(self.builders[ask.ref], submission, ask.operation)
        except RequestRefusedError as err:
            return self._refused(ask, str(err))
        except Exception as err:
            self.broken = err
            return self._failed(ask)

    def _failed(self, ask: Ask) -> ToolResult:
        """The operator's side failed. The job is stopped for it, and the agent told nothing."""
        said = self._refused(ask, "the broker failed")
        return replace(said, outcome=ExitClass.UNKNOWN, retry=Retry.INSPECT_FIRST)

    def _shown(self, ref: str, result: ToolResult) -> JsonObject:
        if not result.data:
            return result.as_json()
        clean = self.builders[ref].clean
        data = for_the_agent(result.data, clean) | _tests_in(result.data, clean)
        return result.as_json() | {"detail": clean(result.detail), "data": data}

    def _write(self, asked: JsonObject, result: ToolResult, seconds: float) -> None:
        line: JsonObject = {
            "schema": "syn137.tool-call/v1",
            "job": self.job,
            "at": datetime.now(UTC).isoformat(timespec="seconds"),
            "contract": result.contract,
            "outcome": result.outcome.value,
            # Why something is refused can name a file, and so say whatever the agent likes.
            "detail": "" if result.outcome is ExitClass.REFUSED else result.detail,
            "seconds": round(seconds, 1),
            "commit": result.data.get("commit"),
            "build_job": result.data.get("job_id"),
        }
        line |= asked | {key: result.data.get(key) for key in _COST}
        with self._writing, self.record.open("a") as record:
            record.write(json.dumps(line) + "\n")

    @contextlib.contextmanager
    def open(self, place: Path, python: str, *, leave: bool = False) -> Iterator[Path]:
        """Answer until the block ends. Yields the client that the agent runs."""
        client = install_client(place, "tool", python)
        with answering(place / "tool.sock", self.answer, leave=leave):
            try:
                yield client
            finally:
                self.submission.is_over.set()
