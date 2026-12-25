"""Start one harness headless, and read what it says it used."""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness
from syn_recipe.evals.pack import Usage
from syn_recipe.runtime.hook_dispatch import (
    HookFailure,
    JsonObject,
    JsonValue,
    as_object,
    as_text,
    parse_object,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from syn_recipe.bundle import Launch
    from syn_recipe.evals.pack import Arm
    from syn_recipe.evals.sandbox import Host, View


@dataclass(frozen=True)
class Session:
    wall_s: float
    timed_out: bool
    over_budget: bool
    # Why the run says nothing about the arm, or empty.
    problem: str
    # As the harness reported them. Empty when it does not say.
    models: tuple[str, ...]
    usage: Usage


_BINARIES = {Harness.CLAUDE: "claude", Harness.ANTIGRAVITY: "agy"}


def program(harness: Harness) -> Path:
    """The file that the sandbox starts."""
    binary = _BINARIES.get(harness)
    if binary is None:
        msg = f"the eval runner cannot start {harness} yet"
        raise ValueError(msg)
    return Path(shutil.which(binary) or binary).resolve()


def installed_version(harness: Harness) -> str:
    real = program(harness)
    binary = _BINARIES[harness]
    said, meant = (
        subprocess.run([name, "--version"], capture_output=True, text=True, check=True).stdout
        for name in (str(real), binary)
    )
    # The sandbox starts the file itself. A launcher such as mise decides by the name it is
    # called by, so it would start something else.
    if said != meant:
        msg = f"{binary} is only a link to {real}; put its own program first in PATH"
        raise ValueError(msg)
    return meant.split()[0]


def _argv(arm: Arm, prompt: str, budget_usd: float | None) -> list[str]:
    if arm.harness is Harness.CLAUDE:
        return [
            *("claude", "-p", prompt, "--output-format", "json"),
            *("--model", arm.model, "--effort", str(arm.effort)),
            *(() if budget_usd is None else ("--max-budget-usd", str(budget_usd))),
            # Nothing from the machine it runs on: only the recipe may add to the agent.
            *("--setting-sources", "", "--strict-mcp-config", "--dangerously-skip-permissions"),
        ]
    if arm.harness is Harness.ANTIGRAVITY:
        return [
            *("agy", "-p", prompt, "--output-format", "json", "--model", arm.model),
            *("--dangerously-skip-permissions", "--no-server"),
        ]
    msg = f"the eval runner cannot start {arm.harness} yet"
    raise ValueError(msg)


def run(
    arm: Arm,
    prompt: str,
    launch: Launch,
    host: Host,
    view: View,
    *,
    home: Path,
    wall_limit_s: float,
    budget_usd: float | None,
    log: Path,
    note: Callable[[bool], None],
) -> Session:
    """``note(True)`` is called before the harness starts, and ``note(False)`` if it cannot."""
    argv = host.sandbox.wrap([*_argv(arm, prompt, budget_usd), *launch.argv], view)
    env = host.env(home) | dict(launch.env)
    started = time.monotonic()
    with log.open("wb") as out, log.with_suffix(".stderr").open("wb") as err:
        # Before, because from the start on it can cost money.
        note(True)
        try:
            process = subprocess.Popen(
                argv,
                cwd=view.workspace,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
        except OSError:
            note(False)
            raise
        timed_out = False
        try:
            process.wait(timeout=wall_limit_s)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()
    wall_s = time.monotonic() - started
    try:
        report = parse_object(log.read_bytes(), "the report")
    except HookFailure:
        report = {}
    session = _read(arm, report, wall_s, timed_out)
    if process.returncode and not (session.problem or timed_out or session.over_budget):
        # Whatever its report says.
        return replace(session, problem=f"{arm.harness} exited with {process.returncode}")
    return session


def _count(value: JsonValue) -> int:
    return value if _is_count(value) and isinstance(value, int) else 0


def _is_count(value: JsonValue) -> bool:
    # A bool is an int too.
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _price(value: JsonValue) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Also false for NaN. JSON can hold 1e999, which Python reads as infinity.
    return float(value) if 0 <= value <= sys.float_info.max else None


def _read(arm: Arm, report: JsonObject, wall_s: float, timed_out: bool) -> Session:
    usage = as_object(report.get("usage"))
    if arm.harness is Harness.ANTIGRAVITY:
        ok = report.get("status") == "SUCCESS"
        return Session(
            wall_s=wall_s,
            timed_out=timed_out,
            over_budget=False,
            problem="" if ok or timed_out else f"agy ended with {report.get('status')}",
            models=(),
            usage=Usage(
                input_tokens=_count(usage.get("input_tokens")),
                cache_read_tokens=_count(usage.get("cache_read_tokens")),
                output_tokens=_count(usage.get("output_tokens")),
            ),
        )
    models = as_object(report.get("modelUsage"))
    written = {m: _count(as_object(used).get("outputTokens")) for m, used in models.items()}
    others = written.keys() - {arm.model, *arm.helper_models}
    mine = written.get(arm.model, 0)
    # Without full counts nobody knows how much a helper did. The counts per model include
    # everything in `usage`, and may include more.
    total = sum(written.values())
    counted = all(_is_count(as_object(u).get("outputTokens")) for u in models.values())
    counted = counted and _is_count(usage.get("output_tokens"))
    counted = counted and total >= _count(usage.get("output_tokens"))
    mostly_mine = counted and mine > total - mine
    if len(models) == 1:
        # Nobody else to credit, so it may leave the count out. A wrong one is still wrong.
        only = as_object(next(iter(models.values())))
        mostly_mine = _is_count(usage.get("output_tokens", 0)) and (
            (bool(only) and "outputTokens" not in only)
            or (_is_count(only.get("outputTokens")) and total >= _count(usage.get("output_tokens")))
        )
    ran = arm.model in models and not others and mostly_mine
    subtype = as_text(report.get("subtype"))
    over_budget = subtype == "error_max_budget_usd"
    problem = ""
    # Before the limits: a loss of another model is not a loss of this one.
    if models and not ran:
        problem = f"asked for {arm.model}, ran {', '.join(models)}"
    elif not (timed_out or over_budget):
        if subtype != "success" or report.get("is_error") is not False:
            problem = f"claude ended with {subtype or 'no report'}"
        elif not ran:
            problem = "claude does not say which model ran"
    # Claude Code prices each model itself and says on what basis.
    listed = bool(models) and all(
        as_object(used).get("costBasis") == "list" for used in models.values()
    )
    cost = _price(report.get("total_cost_usd")) if listed else None
    return Session(
        wall_s=wall_s,
        timed_out=timed_out,
        over_budget=over_budget,
        problem=problem,
        models=tuple(sorted(models)),
        usage=Usage(
            input_tokens=_count(usage.get("input_tokens")),
            cache_read_tokens=_count(usage.get("cache_read_input_tokens")),
            cache_write_tokens=_count(usage.get("cache_creation_input_tokens")),
            output_tokens=_count(usage.get("output_tokens")),
            cost_usd=cost,
            price_source=None if cost is None else "list price",
        ),
    )
