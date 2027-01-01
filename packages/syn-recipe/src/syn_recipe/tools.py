"""Call one operation of a contracted tool, the same way from every harness."""

from __future__ import annotations

import contextlib
import re
import tempfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from syn_recipe.loader import RecipeError
from syn_recipe.manifest import ExitClass, ExitCode, Retry, ToolContract, ToolManifest
from syn_recipe.runtime.hook_dispatch import HookFailure, JsonObject, parse_object
from syn_recipe.tool_files import StoppedError, start

if TYPE_CHECKING:
    from collections.abc import Mapping
    from contextlib import AbstractContextManager
    from pathlib import Path
    from typing import IO

    from syn_recipe.loader import Tool
    from syn_recipe.tool_files import Outbox

MAX_OUTPUT_BYTES = 4 * 1024 * 1024
_UNDECLARED = "the contract does not declare this exit code"


class InvalidCallError(ValueError):
    """The call does not fit the contract, so nothing was run."""


@dataclass(frozen=True)
class ToolResult:
    """``outcome`` is what the exit code MEANS. A failed test run is a result, not an error."""

    contract: str
    operation: str
    outcome: ExitClass
    retry: Retry
    exit_code: int | None
    detail: str
    data: JsonObject
    # Of an answer over HTTP. A program has none, and then nothing is said about it.
    status: int | None = None

    def as_json(self) -> JsonObject:
        said: JsonObject = {
            "schema": "apss.tool-result/v1",
            "contract": self.contract,
            "operation": self.operation,
            "outcome": self.outcome.value,
            "retry": self.retry.value,
            "exit_code": self.exit_code,
            "detail": self.detail,
            "data": self.data,
        }
        return said if self.status is None else said | {"status": self.status}


def build_argv(tool: Tool, operation: str, inputs: Mapping[str, str]) -> tuple[str, ...]:
    manifest = tool.manifest
    if not isinstance(manifest, ToolManifest):
        msg = f"tool {tool.ref} is no program: only the broker of a job can send its requests"
        raise RecipeError(msg)
    contract = manifest.contract
    if contract is None:
        msg = f"tool {tool.ref} has no contract"
        raise RecipeError(msg)
    op = next((o for o in contract.operations if o.name == operation), None)
    if op is None:
        known = ", ".join(o.name for o in contract.operations)
        msg = f"{contract.id} has no operation {operation!r}; it has {known}"
        raise InvalidCallError(msg)
    if set(inputs) != set(op.input.properties):
        msg = f"{operation} takes exactly: {', '.join(sorted(op.input.properties))}"
        raise InvalidCallError(msg)
    for name, value in inputs.items():
        if not op.input.properties[name].accepts(value):
            msg = f"{operation}: {name} does not accept {value!r}"
            raise InvalidCallError(msg)
    command = manifest.command
    if command.startswith("."):
        command = str((tool.directory / command).resolve())
    # One pass over the template, so a value that contains "{sha}" stays a value.
    filled = (re.sub(r"\{([a-z][a-z0-9_]*)\}", lambda m: inputs[m[1]], part) for part in op.argv)
    return (command, *manifest.args, *filled)


def refuse_files(tool: Tool, operation: str) -> None:
    """For whoever has no place for files. The tool would run, and its files would be lost."""
    contract = tool.manifest.contract
    if contract and any(o.returns_files for o in contract.operations if o.name == operation):
        msg = (
            f"{operation} returns files, and only a job can take them: use it with "
            "`python -m syn_recipe.jobs run`, or in a workflow phase that names a recipe"
        )
        raise InvalidCallError(msg)


def _answer(stdout: IO[bytes]) -> JsonObject | None:
    stdout.seek(0)
    out = stdout.read(MAX_OUTPUT_BYTES + 1)
    try:
        return parse_object(out, "stdout") if len(out) <= MAX_OUTPUT_BYTES else None
    except HookFailure:
        return None


def call(
    tool: Tool,
    operation: str,
    inputs: Mapping[str, str],
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    starting: AbstractContextManager[object] | None = None,
    outbox: Outbox | None = None,
) -> ToolResult:
    """``starting`` is held while the process starts, and raises if it may not.

    Only with an ``outbox`` does the tool learn of a place for files. An operation that returns
    some is refused without one.
    """
    argv = build_argv(tool, operation, inputs)
    if outbox is None:
        refuse_files(tool, operation)
    contract = tool.manifest.contract
    assert isinstance(contract, ToolContract)  # build_argv refused otherwise

    def result(
        outcome: ExitClass,
        retry: Retry,
        detail: str,
        code: int | None = None,
        data: JsonObject | None = None,
    ) -> ToolResult:
        name = f"{contract.id}@{contract.version}"
        return ToolResult(name, operation, outcome, retry, code, detail, data or {})

    # A file, not a pipe: see run_tool in hook_dispatch.
    with tempfile.TemporaryFile() as stdout:
        with starting or contextlib.nullcontext():
            try:
                program = start(argv, stdout, cwd, env, outbox, contract.timeout_s)
            except OSError as err:
                return result(ExitClass.REFUSED, Retry.AFTER_FIX_OF_REQUEST, f"cannot start: {err}")
        try:
            code = program.wait()
        except StoppedError as err:
            # The remote side may still be working, so "try again" would be bad advice. What the
            # tool did say is no verdict, but it can name the job to inspect.
            data = _answer(stdout)
            return result(ExitClass.UNKNOWN, Retry.INSPECT_FIRST, str(err), data=data)
        data = _answer(stdout)
    meaning = next(
        (c for c in contract.exit_codes if c.code == code),
        ExitCode.model_validate(
            {"code": 0, "class": "unknown", "retry": "inspect-first", "meaning": _UNDECLARED}
        ),
    )
    if data is None:
        # The verdict is the exit code AND the JSON. A bare exit 0 proves nothing, and a
        # bare exit 1 is also what a crashed script gives.
        is_verdict = meaning.class_ in (ExitClass.PASS, ExitClass.FAIL)
        kept = ExitClass.UNKNOWN if is_verdict else meaning.class_
        retry = Retry.INSPECT_FIRST if is_verdict else meaning.retry
        return result(kept, retry, f"{meaning.meaning}; stdout was not one valid JSON object", code)
    return result(meaning.class_, meaning.retry, meaning.meaning, code, data)
