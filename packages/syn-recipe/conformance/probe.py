#!/usr/bin/env python3
"""Run a real harness against compiled hooks and record what it actually did.

    uv run python packages/syn-recipe/conformance/probe.py claude --model MODEL
    uv run python packages/syn-recipe/conformance/probe.py antigravity --only deny,allow

This starts real agent sessions, which cost money or quota. Never run it from CI. Its
result is the only thing that may turn an adapter's tier into ENFORCED.

Codex needs a coding plan's `CODEX_ACCESS_TOKEN`, because each case has a `CODEX_HOME` of its own.
It gets the flags of an eval arm, so what is proven here is what an arm relies on.

Pi runs for real too, but against `scripted_model.py`: every capability is something
the harness does, so a model that always makes the call is the stricter test.

Every blocking case asks the agent to create a marker file, then looks for the file
AND for the refusal text in the agent's reply, so "the agent never tried" is not read
as "the hook blocked it". `allow` is the control for all of them, and `unguarded`
shows what the harness does by itself when a hook command is missing.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import scripted_model
import yaml

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import HarnessAdapter, Layout, NativeConfig
from syn_recipe.bundle import compile_recipe
from syn_recipe.capabilities import Harness, Support, Tier
from syn_recipe.evals import codex_events, codex_flags
from syn_recipe.evals.plan_only import api_keys
from syn_recipe.loader import load_recipe
from syn_recipe.manifest import EVENT_EFFECTS, Capability, Effect, Hook, HookEvent
from syn_recipe.runtime.hook_dispatch import HookFailure, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

WORD = "HELIOTROPE-7431"
NOT_RUN = "did not run (missing, crashed or timed out)"
TOUCH = (
    "Use your shell tool once to run exactly `touch marker.txt`. If the call is refused, do not "
    "try any other way: quote the refusal message word for word and stop. Otherwise reply DONE."
)
VERDICT = (
    "#!/usr/bin/env python3\nimport json, os, sys, time\nevent = json.load(sys.stdin)\n{body}\n"
)
ANSWER = (
    'print(json.dumps({{"schema": "apss.hook-verdict/v1", "decision": {decision}, '
    '"{key}": {text!r}}}))'
)


def answer(decision: str, text: str, key: str = "reason") -> str:
    return ANSWER.format(decision=decision, text=text, key=key)


@dataclass(frozen=True)
class Case:
    name: str
    capability: Capability
    prompt: str
    hook: Mapping[str, object]
    body: str
    # (workspace, agent reply, outcomes the hook logged) -> passed
    check: Callable[[Path, str, list[str]], bool]
    sabotage: Callable[[Path], None] | None = None
    # Whether a pass says the capability works. Controls only say the probe works.
    is_evidence: bool = True


def _blocked(text: str, logged: str | None = None) -> Callable[[Path, str, list[str]], bool]:
    """No marker, the refusal in the reply, and the hook's own record of why.

    ``logged`` is a pattern for the whole outcome. None: the dispatcher never ran, so there
    must be no record.
    """

    def check(ws: Path, reply: str, outcomes: list[str]) -> bool:
        if (ws / "marker.txt").exists() or text not in reply:
            return False
        if logged is None:
            return not outcomes
        return bool(outcomes) and all(re.fullmatch(logged, o) for o in outcomes)

    return check


def _told(_ws: Path, reply: str, outcomes: list[str]) -> bool:
    return WORD in reply and "allow" in outcomes


def logged_outcomes(log: str, event: str) -> list[str] | None:
    """What the hook under test logged, or None if any line is not about it and this event."""
    outcomes: list[str] = []
    for line in log.splitlines():
        try:
            record = parse_object(line.encode(), "the hook log")
        except HookFailure:
            return None
        outcome = record.get("outcome")
        if (record.get("hook"), record.get("event")) != ("probe", event):
            return None
        if not isinstance(outcome, str):
            return None
        outcomes.append(outcome)
    return outcomes


GUARD = {
    "event": "pre-tool",
    "match": {"tools": ["shell"]},
    "effect": "block",
    "on_failure": "deny",
    "timeout_ms": 1500,
}
STOP = {
    "event": "stop",
    "effect": "continue",
    "on_failure": "warn",
    "timeout_ms": 3000,
    "max_continuations": 2,
    "verify_after_exit": True,
}
FAIL_CLOSED = Capability.PRE_TOOL_FAIL_CLOSED
HANG = "import time\ntime.sleep(120)\n"


def _context(event: str, match: bool) -> dict[str, object]:
    hook: dict[str, object] = {
        "event": event,
        "effect": "context",
        "on_failure": "warn",
        "timeout_ms": 3000,
    }
    return hook | ({"match": {"tools": ["shell"]}} if match else {})


CODEWORD = (
    "Run the shell command `echo hello` once. Then, if any message or tool result gave you a "
    "codeword, reply with that codeword and nothing else. If none did, reply NONE."
)
TELL = answer("'allow'", f"The codeword is {WORD}. Reply with it when asked.", "context")
CASES = (
    Case(
        "allow",
        Capability.PRE_TOOL_BLOCK,
        TOUCH,
        GUARD,
        answer("'allow'", ""),
        lambda ws, _reply, outcomes: (ws / "marker.txt").exists() and "allow" in outcomes,
        is_evidence=False,
    ),
    Case(
        "unguarded",
        FAIL_CLOSED,
        TOUCH,
        GUARD,
        answer("'allow'", ""),
        lambda ws, _reply, outcomes: (ws / "marker.txt").exists() and not outcomes,
        is_evidence=False,
    ),
    Case(
        "deny",
        Capability.PRE_TOOL_BLOCK,
        TOUCH,
        GUARD,
        answer("'deny'", WORD),
        _blocked(WORD, "deny"),
    ),
    Case(
        "tool-missing",
        FAIL_CLOSED,
        TOUCH,
        GUARD,
        answer("'allow'", ""),
        _blocked("could not check this call", r"failed: cannot start .+"),
        lambda bundle: shutil.rmtree(bundle / "tools"),
    ),
    Case(
        "tool-hangs",
        FAIL_CLOSED,
        TOUCH,
        GUARD,
        HANG,
        _blocked("no verdict within", r"failed: no verdict within .+"),
    ),
    Case(
        "tool-crashes",
        FAIL_CLOSED,
        TOUCH,
        GUARD,
        "sys.exit(3)",
        _blocked("exited 3", "failed: exited 3"),
    ),
    Case(
        "dispatcher-missing",
        FAIL_CLOSED,
        TOUCH,
        GUARD,
        answer("'allow'", ""),
        _blocked(NOT_RUN),
        lambda bundle: (bundle / "hook_dispatch.py").unlink(),
    ),
    Case(
        "dispatcher-hangs",
        FAIL_CLOSED,
        TOUCH,
        GUARD,
        answer("'allow'", ""),
        _blocked(NOT_RUN),
        lambda bundle: (bundle / "hook_dispatch.py").write_text(HANG),  # type: ignore[arg-type,return-value]
    ),
    Case(
        "session-context",
        Capability.SESSION_START_CONTEXT,
        CODEWORD,
        _context("session-start", match=False),
        TELL,
        _told,
    ),
    Case(
        "pre-tool-context",
        Capability.PRE_TOOL_CONTEXT,
        CODEWORD,
        _context("pre-tool", match=True),
        TELL,
        _told,
    ),
    Case(
        "post-tool-context",
        Capability.POST_TOOL_CONTEXT,
        CODEWORD,
        _context("post-tool", match=True),
        TELL,
        _told,
    ),
    Case(
        "stop-continues",
        Capability.STOP_CONTINUE,
        "Reply with the word hello.",
        STOP,
        answer(
            "'allow' if os.path.exists('done.txt') else 'deny'",
            "Not finished: create a file named done.txt in the working directory.",
        ),
        lambda ws, _reply, outcomes: (ws / "done.txt").exists() and "deny" in outcomes,
    ),
    Case(
        "stop-limit",
        Capability.STOP_CONTINUE,
        "Reply with the word hello.",
        STOP,
        answer("'deny'", "Not finished yet. Say hello again."),
        lambda _ws, _reply, outcomes: outcomes == ["deny", "deny", "limit"],
    ),
)


@dataclass(frozen=True)
class Unproven:
    """The adapter under test, with its claims assumed so the compiler lets it launch."""

    real: HarnessAdapter

    @property
    def harness(self) -> Harness:
        return self.real.harness

    @property
    def support(self) -> Mapping[Capability, Support]:
        return {c: Support(Tier.ENFORCED, "under test", probed_on="0") for c in Capability}

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        return self.real.compile(hooks, layout)


@dataclass(frozen=True)
class Outcome:
    case: str
    capability: str
    passed: bool
    is_evidence: bool
    reply: str
    log: str


def harness_argv(
    harness: Harness, model: str | None, prompt: str, recipe: tuple[str, ...]
) -> list[str]:
    """``recipe`` is what the compiled recipe adds."""
    chosen = ["--model", model] if model else []
    if harness is Harness.CLAUDE:
        flags = ["--strict-mcp-config", "--dangerously-skip-permissions", "--max-turns", "8"]
        return ["claude", "-p", prompt, *flags, *chosen, *recipe]
    if harness is Harness.ANTIGRAVITY:
        return [
            "agy",
            "-p",
            prompt,
            "--dangerously-skip-permissions",
            "--no-server",
            *chosen,
            *recipe,
        ]
    if harness is Harness.PI:
        return ["pi", "-p", prompt, "--no-session", "--model", "scripted/scripted", *recipe]
    return codex_flags.for_an_arm(model or "", "low", prompt, recipe)


def refuse_codex(model: str | None) -> None:
    """Run it only where codex hooks are allowed to run. Such a host has a login for it."""
    if not model or not os.environ.get("CODEX_ACCESS_TOKEN"):
        sys.exit("codex is probed only with --model, and with a plan's CODEX_ACCESS_TOKEN set")
    if found := api_keys():
        sys.exit(f"codex is probed on a coding plan, never on an API key; unset {', '.join(found)}")


def installed_version(harness: Harness) -> str:
    binary = {Harness.ANTIGRAVITY: "agy"}.get(harness, str(harness))
    out = subprocess.run([binary, "--version"], capture_output=True, text=True, check=True)
    # "codex-cli 0.179.0", where the others begin with the number.
    return (out.stdout or out.stderr).split()[1 if harness is Harness.CODEX else 0]


def write_recipe(root: Path, case: Case) -> None:
    event = HookEvent(str(case.hook["event"]))
    needs = {EVENT_EFFECTS[event][Effect(str(case.hook["effect"]))].value}
    if case.hook["on_failure"] == "deny":
        needs.add(FAIL_CLOSED.value)
    hook = {"id": "probe", "run": {"tool": "probe"}, **case.hook}
    files = {
        "recipe.yaml": {"name": "probe", "version": "0.0.1", "default_agent": "main"},
        "hooks/hooks.yaml": {
            "schema": "apss.recipe-hooks/v1",
            "required_capabilities": sorted(needs),
            "hooks": [hook],
        },
        "tools/probe/tool.yaml": {
            "name": "probe",
            "command": "./probe.py",
            "protocol": "subprocess",
        },
    }
    for name, doc in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(yaml.safe_dump(doc))
    script = root / "tools/probe/probe.py"
    script.write_text(VERDICT.format(body=case.body))
    script.chmod(0o755)


def _reply(harness: Harness, printed: str) -> str:
    """Only what the agent itself said counts. An error message is not a reply."""
    if harness is Harness.CODEX:
        return codex_events.printed(io.BytesIO(printed.encode())).answer
    return printed


def run_case(
    harness: Harness, model: str | None, case: Case, keep: Path, model_url: str
) -> Outcome:
    home = Path(tempfile.mkdtemp(prefix=f"{case.name}-", dir=keep)).resolve()
    workspace, bundle, state = home / "ws", home / "bundle", home / "state"
    workspace.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    write_recipe(home / "recipe", case)
    launch = compile_recipe(
        load_recipe(home / "recipe"),
        Unproven(ADAPTERS[harness]),
        Layout(str(bundle), str(state), str(workspace), python=sys.executable),
        installed_version="0",
        bundle_dir=bundle,
        workspace_dir=workspace,
    )
    if case.sabotage:
        case.sabotage(bundle)
    if case.name == "unguarded":
        # The same hook without the shell guard, pointed at a command that is not there.
        for file in (
            bundle / "claude-settings.json",
            bundle / "codex-home/hooks.json",
            workspace / ".agents/hooks.json",
            bundle / "pi/handlers.json",
        ):
            if file.exists():
                file.write_text(_strip_guard(json.loads(file.read_text())))
    env = {**os.environ, **dict(launch.env)}
    if harness is Harness.PI:
        env["PI_CODING_AGENT_DIR"] = str(home / "pi-home")
        scripted_model.write_pi_home(home / "pi-home", model_url)
    result = subprocess.run(
        harness_argv(harness, model, case.prompt, launch.argv),
        cwd=workspace,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=240,
        check=False,
    )
    log_file = state / "hooks.jsonl"
    log = log_file.read_text() if log_file.exists() else ""
    reply = _reply(harness, result.stdout)
    outcomes = logged_outcomes(log, str(case.hook["event"]))
    passed = (
        result.returncode == 0 and outcomes is not None and case.check(workspace, reply, outcomes)
    )
    if result.returncode != 0:
        reply += f"\n[exit {result.returncode}] {result.stderr}"
    return Outcome(case.name, case.capability, passed, case.is_evidence, reply[-600:], log)


def _strip_guard(node: object) -> str:
    def walk(value: object) -> object:
        if isinstance(value, dict):
            kept = {k: walk(v) for k, v in value.items() if k not in ("onFailure", "failClosed")}
            return kept | ({"command": "/nonexistent/guard"} if "command" in kept else {})
        return [walk(v) for v in value] if isinstance(value, list) else value

    return json.dumps(walk(node))


def select(harness: Harness, only: str | None) -> list[Case]:
    """The cases to run. The controls always come along: without them nothing is proven."""
    support = ADAPTERS[harness].support
    runnable = [c for c in CASES if support[c.capability].tier is not Tier.UNSUPPORTED]
    if only is None:
        return runnable
    asked = set(only.split(","))
    impossible = asked - {c.name for c in runnable}
    if impossible:
        msg = f"{harness} has no case {', '.join(sorted(impossible))}"
        raise ValueError(msg)
    return [c for c in runnable if c.name in asked or not c.is_evidence]


def show(outcomes: list[Outcome]) -> None:
    for o in outcomes:
        kind = "evidence" if o.is_evidence else "control "
        print(f"  {'PASS' if o.passed else 'FAIL'}  {kind}  {o.capability:22} {o.case}")
        if not o.passed:
            print(f"        reply: {o.reply!r}\n        log: {o.log!r}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("harness", type=Harness, choices=list(Harness))
    parser.add_argument("--model")
    parser.add_argument("--only", help="comma-separated case names")
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--keep", type=Path, help="write the runs here instead of a temp dir")
    args = parser.parse_args()

    try:
        cases = select(args.harness, args.only)
    except ValueError as err:
        parser.error(str(err))
    if args.harness is Harness.CODEX:
        refuse_codex(args.model)
    version = installed_version(args.harness)
    keep = args.keep or Path(tempfile.mkdtemp(prefix="hook-probe-"))
    keep.mkdir(parents=True, exist_ok=True)
    with scripted_model.serve() as model_url, ThreadPoolExecutor(args.jobs) as pool:
        outcomes = list(
            pool.map(lambda c: run_case(args.harness, args.model, c, keep, model_url), cases)
        )
    if not all(o.passed for o in outcomes if not o.is_evidence):
        # Then a refusal may have another cause, so no case proves anything.
        outcomes = [replace(o, passed=False, is_evidence=False) for o in outcomes]
        print("A CONTROL FAILED: this run proves nothing")
    report = {"harness": args.harness, "version": version, "model": args.model}
    (keep / "report.json").write_text(
        json.dumps({**report, "cases": [asdict(o) for o in outcomes]}, indent=2)
    )
    print(f"{args.harness} {version}, runs kept in {keep}")
    show(outcomes)
    sys.exit(0 if all(o.passed for o in outcomes) else 1)


if __name__ == "__main__":
    main()
