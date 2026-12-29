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
from syn_recipe.runtime.hook_dispatch import as_object, as_text
from syn_recipe.tools import ToolResult

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from syn_recipe.evals.broker import Builder, Submission
    from syn_recipe.jobs.registry import Grant
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# What a build says about its own cost. For the record, not for the agent.
_COST = ("build_secs", "crates_compiled")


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
        ref, operation = as_text(request.get("tool")), as_text(request.get("operation"))
        inputs = {name: as_text(value) for name, value in as_object(request.get("inputs")).items()}
        started = time.monotonic()
        if problem := self._problem(ref, operation, inputs):
            result = self._refused(ref, operation, problem)
            # Such a request may hold anything the agent likes, so it is only counted.
            asked: JsonObject = {}
        else:
            result = self._build(ref, operation, inputs["package"])
            asked = {"tool": ref, "operation": operation, "inputs": dict(inputs)}
        self._write(asked, result, time.monotonic() - started)
        return 200, self._shown(ref, result)

    def _menu(self) -> JsonObject:
        menu: JsonObject = {}
        for ref, grant in self.grants.items():
            operations: JsonObject = {}
            for op in grant.contract.operations:
                takes: list[JsonValue] = [*sorted({*op.input.properties} - BOUND)]
                operations[op.name] = {"takes": takes, "about": op.description}
            menu[ref] = operations
        return menu

    def _problem(self, ref: str, operation: str, inputs: Mapping[str, str]) -> str:
        """In the operator's words alone: nothing the agent wrote is repeated."""
        grant = self.grants.get(ref)
        if grant is None:
            return f"this job has these tools: {', '.join(sorted(self.grants))}"
        asked = next((op for op in grant.contract.operations if op.name == operation), None)
        if asked is None:
            return f"{ref} can: {', '.join(op.name for op in grant.contract.operations)}"
        free = {name: i for name, i in asked.input.properties.items() if name not in BOUND}
        if set(inputs) != set(free):
            return f"{operation} takes exactly: {', '.join(sorted(free))}"
        bad = [name for name, value in inputs.items() if not free[name].accepts(value)]
        return f"{operation} does not accept that {bad[0]}" if bad else ""

    def _refused(self, ref: str, operation: str, why: str) -> ToolResult:
        grant = self.grants.get(ref)
        contract = f"{grant.contract.id}@{grant.contract.version}" if grant else ""
        retry = Retry.AFTER_FIX_OF_REQUEST
        return ToolResult(contract, operation, ExitClass.REFUSED, retry, None, why, {})

    def _build(self, ref: str, operation: str, package: str) -> ToolResult:
        submission = replace(self.submission, package=package)
        try:
            # Before it runs. The builder looks again afterwards, before a verdict counts.
            self.grants[ref].check()
            result = build_workspace(self.builders[ref], submission, operation)
        except RequestRefusedError as err:
            return self._refused(ref, operation, str(err))
        except Exception as err:
            # The operator's side failed. The job is stopped for it, and the agent told nothing.
            self.broken = err
            retry = Retry.INSPECT_FIRST
            return replace(
                self._refused(ref, operation, "the broker failed"),
                outcome=ExitClass.UNKNOWN,
                retry=retry,
            )
        if result.outcome is ExitClass.PASS:
            about = f"{ref} {operation} {package}"
            self.passed.setdefault(as_text(result.data.get("commit")), []).append(about)
        return result

    def _shown(self, ref: str, result: ToolResult) -> JsonObject:
        if not result.data:
            return result.as_json()
        clean = self.builders[ref].clean
        data = for_the_agent(result.data, clean)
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
    def open(self, place: Path, python: str) -> Iterator[Path]:
        """Answer until the block ends. Yields the client that the agent runs."""
        client = install_client(place, "tool", python)
        with answering(place / "tool.sock", self.answer):
            try:
                yield client
            finally:
                self.submission.is_over.set()
