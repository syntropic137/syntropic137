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

from syn_recipe.adapters import ADAPTERS
from syn_recipe.bundle import LaunchRefusedError, refuse_unproven
from syn_recipe.capabilities import Harness
from syn_recipe.evals import claude_models, codex_arm, codex_flags, logins
from syn_recipe.evals.counts import count
from syn_recipe.evals.logins import Login, NoPlanError
from syn_recipe.evals.pack import Usage, may_omit_its_model
from syn_recipe.evals.plan_only import api_keys
from syn_recipe.evals.prompts import project_instructions
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.runtime.hook_dispatch import (
    HookFailure,
    JsonObject,
    JsonValue,
    as_object,
    as_text,
    parse_object,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from syn_recipe.bundle import Launch
    from syn_recipe.evals import pack
    from syn_recipe.evals.pack import Arm
    from syn_recipe.evals.sandbox import Host, View
    from syn_recipe.loader import RecipeExtensions


@dataclass(frozen=True)
class Session:
    wall_s: float
    timed_out: bool
    over_budget: bool
    # Why the run says nothing about the arm, or empty.
    problem: str
    # As the harness reported them. Empty when it does not say.
    models: tuple[str, ...]
    # Whether anything that it printed or wrote down shows an answer of a model.
    output_seen: bool
    usage: Usage
    login: pack.Login = "unknown"


_BINARIES = {Harness.CLAUDE: "claude", Harness.CODEX: "codex"}


def program(harness: Harness) -> Path:
    """The file that the sandbox starts. Not even looked for if it could not log in."""
    logins.refuse_unusable(harness)
    binary = _BINARIES[harness]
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
    # "codex-cli 0.179.0", where the others begin with the number.
    return meant.split()[1 if harness is Harness.CODEX else 0]


def _refuse_api_keys() -> None:
    """None is handed over anyway, see `Host`. But who has one set may believe that it is used."""
    if found := api_keys():
        msg = f"an arm runs on a coding plan, never on an API key; unset {', '.join(found)}"
        raise SandboxError(msg)


def refuse_early(arms: Sequence[Arm], recipe: RecipeExtensions) -> None:
    """What would stop an arm anyway, before the sessions of the other arms are paid for."""
    _refuse_api_keys()
    for arm in arms:
        logins.refuse_unusable(arm.harness)
    if any(arm.harness is Harness.CODEX for arm in arms):
        version = installed_version(Harness.CODEX)
        if why := codex_flags.too_old(version):
            raise LaunchRefusedError(why)
        try:
            refuse_unproven(recipe, ADAPTERS[Harness.CODEX], version)
        except LaunchRefusedError as err:
            msg = f"{err}. The probe of Codex's hooks has to pass first, see ADR-081 D3"
            raise LaunchRefusedError(msg) from err


def _argv(
    arm: Arm,
    prompt: str,
    budget_usd: float | None,
    recipe: tuple[str, ...],
    instructions: Path | None,
) -> list[str]:
    """``recipe`` is what the compiled recipe adds, and ``instructions`` the project's AGENTS.md.

    Codex reads that file by itself.
    """
    if arm.harness is Harness.CODEX:
        return codex_flags.for_an_arm(arm.model, str(arm.effort), prompt, recipe)
    return [
        *("claude", "-p", prompt, "--output-format", "json"),
        *("--model", arm.model, "--effort", str(arm.effort)),
        *(() if budget_usd is None else ("--max-budget-usd", str(budget_usd))),
        # Nothing from the machine it runs on: only the recipe may add to the agent.
        *("--setting-sources", "", "--strict-mcp-config", "--dangerously-skip-permissions"),
        *(("--append-system-prompt-file", str(instructions)) if instructions else ()),
        *recipe,
    ]


def run(
    arm: Arm,
    prompt: str,
    launch: Launch,
    host: Host,
    view: View,
    *,
    home: Path,
    client: Path,
    wall_limit_s: float,
    budget_usd: float | None,
    log: Path,
    note: Callable[[bool], None],
) -> Session:
    """``note(True)`` is called before the harness starts, and ``note(False)`` if it cannot."""
    _refuse_api_keys()
    if arm.harness is Harness.CODEX:
        launch, view = codex_arm.ready(launch, host, view, home, client)
    env = host.env(home) | dict(launch.env)
    instructions = project_instructions(view.workspace)
    argv = host.sandbox.wrap(_argv(arm, prompt, budget_usd, launch.argv, instructions), view)
    status = host.sandbox.wrap(logins.command(arm.harness, _BINARIES[arm.harness]), view)
    login = Login(arm.harness, status, env, view.workspace)
    before = _kind(login)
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
    # The agent may have taken away the rights that asking and reading need.
    for place in (view.workspace, home):
        place.chmod(0o700)
    session = _on_a_plan(_session(arm, log, home, wall_s, timed_out), login, before)
    if process.returncode and not (session.problem or timed_out or session.over_budget):
        # Whatever its report says.
        return replace(session, problem=f"{arm.harness} exited with {process.returncode}")
    return session


def _kind(login: Login) -> str:
    try:
        return login.kind()
    except NoPlanError as err:
        raise SandboxError(str(err)) from err


def _on_a_plan(session: Session, login: Login, before: str) -> Session:
    """Whatever stopped the session: a loss on another login is no loss, and no free try either."""
    if why := login.objection(before):
        problem = "; ".join(filter(None, (f"lost its login: {why}", session.problem)))
        return replace(session, login="lost", problem=problem)
    return replace(session, login="plan checked")


def _session(arm: Arm, log: Path, home: Path, wall_s: float, timed_out: bool) -> Session:
    if arm.harness is Harness.CODEX:
        seen = codex_arm.read(arm, log, home, was_stopped=timed_out)
        # It has no switch for a budget, so it cannot have stopped at one.
        return Session(
            wall_s, timed_out, False, seen.problem, seen.models, seen.output_seen, seen.usage
        )
    printed = log.read_bytes()
    try:
        report = parse_object(printed, "the report")
        has_output = claude_models.has_output(report)
    except HookFailure:
        # It can have held an answer, and with it the model that gave it is lost too.
        report, has_output = {}, bool(printed.strip())
    return _read_claude(arm, report, wall_s, timed_out, has_output=has_output)


def _price(value: JsonValue) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Also false for NaN. JSON can hold 1e999, which Python reads as infinity.
    return float(value) if 0 <= value <= sys.float_info.max else None


def _did_the_work(arm: Arm, models: JsonObject, usage: JsonObject) -> bool:
    is_declared = not models.keys() - {arm.model, *arm.helper_models}
    return is_declared and claude_models.is_from(arm.model, models, usage)


def _problem(
    arm: Arm, report: JsonObject, models: JsonObject, *, was_stopped: bool, has_output: bool
) -> str:
    ran = _did_the_work(arm, models, as_object(report.get("usage")))
    # Before the limits: a loss of another model is not a loss of this one.
    if models and not ran:
        return f"asked for {arm.model}, ran {', '.join(models)}"
    subtype = as_text(report.get("subtype"))
    if not was_stopped and (subtype != "success" or report.get("is_error") is not False):
        return f"claude ended with {subtype or 'no report'}"
    if ran or may_omit_its_model(was_stopped=was_stopped, has_output=has_output):
        return ""
    return "claude does not say which model ran"


def _read_claude(
    arm: Arm, report: JsonObject, wall_s: float, timed_out: bool, *, has_output: bool
) -> Session:
    usage, models = as_object(report.get("usage")), as_object(report.get("modelUsage"))
    over_budget = as_text(report.get("subtype")) == "error_max_budget_usd"
    was_stopped = timed_out or over_budget
    # It can be stopped before its first answer, and then it is like one that says nothing.
    is_silent = may_omit_its_model(was_stopped=was_stopped, has_output=has_output)
    is_silent = is_silent and models.keys() <= {arm.model, *arm.helper_models}
    ran = {} if is_silent else models
    # Claude Code prices each model itself and says on what basis.
    listed = bool(models) and all(
        as_object(used).get("costBasis") == "list" for used in models.values()
    )
    cost = _price(report.get("total_cost_usd")) if listed else None
    return Session(
        wall_s=wall_s,
        timed_out=timed_out,
        over_budget=over_budget,
        problem=_problem(arm, report, ran, was_stopped=was_stopped, has_output=has_output),
        models=tuple(sorted(ran)),
        output_seen=has_output,
        usage=Usage(
            input_tokens=count(usage.get("input_tokens")),
            cache_read_tokens=count(usage.get("cache_read_input_tokens")),
            cache_write_tokens=count(usage.get("cache_creation_input_tokens")),
            output_tokens=claude_models.written(models, usage),
            cost_usd=cost,
            price_source=None if cost is None else "list price",
        ),
    )
