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
from syn_recipe.evals.pack import Usage
from syn_recipe.evals.plan_only import refuse_for_arms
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
    usage: Usage
    login: logins.State = "unknown"
    # As the operator stated it.
    stated_plan: str = ""


_BINARIES = {Harness.CLAUDE: "claude", Harness.ANTIGRAVITY: "agy", Harness.CODEX: "codex"}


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
    # "codex-cli 0.179.0", where the others begin with the number.
    return meant.split()[1 if harness is Harness.CODEX else 0]


def refuse_early(arms: Sequence[Arm], recipe: RecipeExtensions, host: Host | None) -> None:
    """What would stop an arm anyway, before the sessions of the other arms are paid for."""
    refuse_for_arms(host.handed if host else ())
    for arm in arms:
        logins.refuse_unknown(arm.harness, host.plan_of(arm.harness) if host else "")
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

    The other two harnesses read that file by themselves.
    """
    if arm.harness is Harness.CODEX:
        return codex_flags.for_an_arm(arm.model, str(arm.effort), prompt, recipe)
    if arm.harness is Harness.CLAUDE:
        return [
            *("claude", "-p", prompt, "--output-format", "json"),
            *("--model", arm.model, "--effort", str(arm.effort)),
            *(() if budget_usd is None else ("--max-budget-usd", str(budget_usd))),
            # Nothing from the machine it runs on: only the recipe may add to the agent.
            *("--setting-sources", "", "--strict-mcp-config", "--dangerously-skip-permissions"),
            *(("--append-system-prompt-file", str(instructions)) if instructions else ()),
            *recipe,
        ]
    if arm.harness is Harness.ANTIGRAVITY:
        return [
            *("agy", "-p", prompt, "--output-format", "json", "--model", arm.model),
            *("--dangerously-skip-permissions", "--no-server"),
            *recipe,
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
    client: Path,
    wall_limit_s: float,
    budget_usd: float | None,
    log: Path,
    note: Callable[[bool], None],
) -> Session:
    """``note(True)`` is called before the harness starts, and ``note(False)`` if it cannot."""
    refuse_for_arms(host.handed)
    logins.refuse_unknown(arm.harness, host.plan_of(arm.harness))
    if arm.harness is Harness.CODEX:
        launch, view = codex_arm.ready(launch, host, view, home, client)
    env = host.env(home) | dict(launch.env)
    instructions = project_instructions(view.workspace)
    argv = host.sandbox.wrap(_argv(arm, prompt, budget_usd, launch.argv, instructions), view)
    # Not in the workspace: the agent can close that, and its files are not the session's settings.
    login = _login(arm.harness, host, replace(view, workspace=_empty(home)), env)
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
    session = _session(arm, log, home, wall_s, timed_out)
    session = _on_a_plan(session, login, before, host.plan_of(arm.harness))
    if process.returncode and not (session.problem or timed_out or session.over_budget):
        # Whatever its report says.
        return replace(session, problem=f"{arm.harness} exited with {process.returncode}")
    return session


def _empty(home: Path) -> Path:
    """Beside the agent's home, where it does not see it."""
    place = home.with_name("login-check")
    place.mkdir()
    return place


def _login(which: Harness, host: Host, view: View, env: dict[str, str]) -> logins.Login | None:
    """None if only the operator can say what it is."""
    argv = logins.command(which, _BINARIES[which])
    return logins.Login(which, host.sandbox.wrap(argv, view), env, view.workspace) if argv else None


def _kind(login: logins.Login | None) -> str:
    try:
        return login.kind() if login else ""
    except logins.NoPlanError as err:
        raise SandboxError(str(err)) from err


def _on_a_plan(
    session: Session, login: logins.Login | None, before: str, stated_plan: str
) -> Session:
    """Whatever stopped the session: a loss on another login is no loss."""
    if login is None:
        return replace(session, login="plan stated", stated_plan=stated_plan)
    if why := login.objection(before):
        return replace(session, problem=session.problem or why)
    return replace(session, login="plan checked")


def _session(arm: Arm, log: Path, home: Path, wall_s: float, timed_out: bool) -> Session:
    if arm.harness is Harness.CODEX:
        seen = codex_arm.read(arm, log, home, was_stopped=timed_out)
        # It has no switch for a budget, so it cannot have stopped at one.
        return Session(wall_s, timed_out, False, seen.problem, seen.models, seen.usage)
    try:
        report = parse_object(log.read_bytes(), "the report")
    except HookFailure:
        report = {}
    return _read(arm, report, wall_s, timed_out)


def _price(value: JsonValue) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    # Also false for NaN. JSON can hold 1e999, which Python reads as infinity.
    return float(value) if 0 <= value <= sys.float_info.max else None


def _read(arm: Arm, report: JsonObject, wall_s: float, timed_out: bool) -> Session:
    read = _read_antigravity if arm.harness is Harness.ANTIGRAVITY else _read_claude
    return read(arm, report, wall_s, timed_out)


def _read_antigravity(_: Arm, report: JsonObject, wall_s: float, timed_out: bool) -> Session:
    usage = as_object(report.get("usage"))
    ok = report.get("status") == "SUCCESS"
    return Session(
        wall_s=wall_s,
        timed_out=timed_out,
        over_budget=False,
        problem="" if ok or timed_out else f"agy ended with {report.get('status')}",
        models=(),
        usage=Usage(
            input_tokens=count(usage.get("input_tokens")),
            cache_read_tokens=count(usage.get("cache_read_tokens")),
            output_tokens=count(usage.get("output_tokens")),
        ),
    )


def _did_the_work(arm: Arm, models: JsonObject, usage: JsonObject) -> bool:
    is_declared = not models.keys() - {arm.model, *arm.helper_models}
    return is_declared and claude_models.is_from(arm.model, models, usage)


def _problem(arm: Arm, report: JsonObject, models: JsonObject, *, was_stopped: bool) -> str:
    ran = _did_the_work(arm, models, as_object(report.get("usage")))
    # Before the limits: a loss of another model is not a loss of this one.
    if models and not ran:
        return f"asked for {arm.model}, ran {', '.join(models)}"
    if was_stopped:
        return ""
    subtype = as_text(report.get("subtype"))
    if subtype != "success" or report.get("is_error") is not False:
        return f"claude ended with {subtype or 'no report'}"
    return "" if ran else "claude does not say which model ran"


def _read_claude(arm: Arm, report: JsonObject, wall_s: float, timed_out: bool) -> Session:
    usage, models = as_object(report.get("usage")), as_object(report.get("modelUsage"))
    over_budget = as_text(report.get("subtype")) == "error_max_budget_usd"
    # Claude Code prices each model itself and says on what basis.
    listed = bool(models) and all(
        as_object(used).get("costBasis") == "list" for used in models.values()
    )
    cost = _price(report.get("total_cost_usd")) if listed else None
    return Session(
        wall_s=wall_s,
        timed_out=timed_out,
        over_budget=over_budget,
        problem=_problem(arm, report, models, was_stopped=timed_out or over_budget),
        models=tuple(sorted(models)),
        usage=Usage(
            input_tokens=count(usage.get("input_tokens")),
            cache_read_tokens=count(usage.get("cache_read_input_tokens")),
            cache_write_tokens=count(usage.get("cache_creation_input_tokens")),
            output_tokens=count(usage.get("output_tokens")),
            cost_usd=cost,
            price_source=None if cost is None else "list price",
        ),
    )
