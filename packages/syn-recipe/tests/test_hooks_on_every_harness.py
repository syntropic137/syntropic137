"""Compile a hook, then run the exact command the harness would run, through sh."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from typing import TYPE_CHECKING

import pytest
from recipe_fixtures import (
    ALLOW,
    CONTEXT,
    DENY,
    GUARD,
    STOP,
    Compiled,
    commands,
    compile_for,
    denial,
    run_hook,
    shell_payload,
)

from syn_recipe.adapters import base
from syn_recipe.capabilities import Harness

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

every_harness = pytest.mark.parametrize("harness", list(Harness))


def ask(compiled: Compiled, harness: Harness, command: str = "ls") -> str:
    (hook,) = commands(compiled, harness, "pre-tool")
    payload = shell_payload(harness, command, compiled.workspace)
    return run_hook(hook, payload, compiled.workspace)


@every_harness
def test_a_refusal_reaches_the_harness_in_its_own_words(tmp_path: Path, harness: Harness) -> None:
    compiled = compile_for(tmp_path, harness, [GUARD], DENY)
    assert denial(harness, ask(compiled, harness)) == "guard: no"


@every_harness
def test_no_objection_prints_nothing_at_all(tmp_path: Path, harness: Harness) -> None:
    # agy reads {"decision": "allow"} as approval, which would skip the user's own prompt.
    assert ask(compile_for(tmp_path, harness, [GUARD], ALLOW), harness) == ""


@every_harness
def test_the_guard_sees_the_real_command(tmp_path: Path, harness: Harness) -> None:
    script = f"if event['tool']['command'] == 'rm it':\n    {DENY}\nelse:\n    {ALLOW}"
    compiled = compile_for(tmp_path, harness, [GUARD], script)
    assert denial(harness, ask(compiled, harness, "rm it"))
    assert ask(compiled, harness, "ls") == ""


def _delete_tool(bundle: Path) -> None:
    shutil.rmtree(bundle / "tools")


def _delete_dispatcher(bundle: Path) -> None:
    (bundle / "hook_dispatch.py").unlink()


def _dispatcher(text: str) -> Callable[[Path], None]:
    def write(bundle: Path) -> None:
        (bundle / "hook_dispatch.py").write_text(text)

    return write


@every_harness
@pytest.mark.parametrize(
    "broken",
    [
        pytest.param(_delete_tool, id="tool missing"),
        pytest.param(_delete_dispatcher, id="dispatcher missing"),
        pytest.param(_dispatcher("raise SystemExit(1)"), id="dispatcher crashes"),
        pytest.param(_dispatcher("pass"), id="dispatcher silent"),
        pytest.param(_dispatcher("print('Traceback: {}')"), id="dispatcher prints noise"),
        pytest.param(_dispatcher("print('{\"allow\": true}')"), id="somebody else's JSON"),
        pytest.param(_dispatcher("print('{}')"), id="no objection without the mark"),
        pytest.param(_dispatcher(r"print('{\\0}')"), id="a NUL"),
        pytest.param(
            _dispatcher("print('syn-hook-answer:{}', flush=True); raise SystemExit(1)"),
            id="an answer, then a crash",
        ),
        pytest.param(
            _dispatcher(
                "import signal, time\nfor s in (signal.SIGALRM, signal.SIGTERM):\n"
                "    signal.signal(s, signal.SIG_IGN)\ntime.sleep(60)"
            ),
            id="hangs and ignores signals",
        ),
        pytest.param(_dispatcher("import time; time.sleep(60)"), id="dispatcher hangs"),
    ],
)
def test_a_broken_guard_blocks(
    tmp_path: Path,
    harness: Harness,
    broken: Callable[[Path], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(base, "_START_MARGIN_S", 0)
    compiled = compile_for(tmp_path, harness, [GUARD | {"timeout_ms": 1000}], ALLOW)
    broken(compiled.bundle)
    assert "blocked" in (denial(harness, ask(compiled, harness)) or "")


@pytest.mark.parametrize(
    "script",
    [
        pytest.param("sys.exit(3)", id="crash"),
        pytest.param("print('allow')", id="not json"),
        pytest.param("print('[]')", id="not an object"),
        pytest.param('print(\'{"decision": "allow"}\')', id="no schema"),
        pytest.param(ALLOW.replace('"allow"', '"maybe"'), id="unknown decision"),
        pytest.param(ALLOW.replace("}))", ', "x": 1}))'), id="unknown field"),
        pytest.param(f"{ALLOW}\nprint('trailing')", id="trailing output"),
        pytest.param(f"{ALLOW}\nsys.stdout.flush()\nsys.exit(1)", id="allow, then crash"),
    ],
)
def test_a_guard_tool_without_a_clean_verdict_blocks(tmp_path: Path, script: str) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD], script)
    assert "could not check" in (denial(Harness.CLAUDE, ask(compiled, Harness.CLAUDE)) or "")


@pytest.mark.parametrize("name", ["sh", "dash", "bash", "zsh"])
@pytest.mark.parametrize("script", [ALLOW, DENY])
def test_every_shell_gives_the_same_answer(tmp_path: Path, name: str, script: str) -> None:
    shell = shutil.which(name)
    if shell is None:
        pytest.skip(f"{name} is not installed")
    # Bigger than a pipe buffer, and full of what a careless shell would expand.
    command = "echo '$(x) `y` %s \\0 \\n' " + "é" * 100_000
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD], script)
    (hook,) = commands(compiled, Harness.CLAUDE, "pre-tool")
    payload = shell_payload(Harness.CLAUDE, command, compiled.workspace)
    out = run_hook(hook, payload, compiled.workspace, shell)
    assert denial(Harness.CLAUDE, out) == ("guard: no" if script == DENY else None)


BLOCKED = "guard did not run (missing, crashed or timed out), so this call is blocked"


@pytest.mark.parametrize("name", ["sh", "dash", "bash", "zsh"])
@pytest.mark.parametrize(
    ("before", "dispatcher"),
    [
        pytest.param("", "import time; time.sleep(60)", id="hangs"),
        pytest.param("", "raise SystemExit(1)", id="crashes"),
        pytest.param("", "print('syn-hook-answer:{\"allow\": true}')", id="not a refusal"),
        pytest.param("", "print('noise'); print('syn-hook-answer:{}')", id="noise first"),
        pytest.param("exec 0<&-; ", "print('syn-hook-answer:{}')", id="stdin closed"),
        pytest.param("sleep() { return 1; }; ", "import time; time.sleep(60)", id="sleep broken"),
    ],
)
def test_every_shell_refuses_when_the_guard_breaks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, before: str, dispatcher: str
) -> None:
    shell = shutil.which(name)
    if shell is None:
        pytest.skip(f"{name} is not installed")
    monkeypatch.setattr(base, "_START_MARGIN_S", 0)
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD | {"timeout_ms": 1000}])
    # Reading stdin fails when it is closed, as the real dispatcher does.
    text = f"import sys; sys.stdin.buffer.read(); {dispatcher}"
    (compiled.bundle / "hook_dispatch.py").write_text(text)
    (hook,) = commands(compiled, Harness.CLAUDE, "pre-tool")
    out = run_hook(before + hook, {}, compiled.workspace, shell)
    assert denial(Harness.CLAUDE, out) == BLOCKED


@pytest.mark.parametrize("name", ["sh", "dash", "bash", "zsh"])
def test_nobody_waits_for_a_process_left_behind(tmp_path: Path, name: str) -> None:
    shell = shutil.which(name)
    if shell is None:
        pytest.skip(f"{name} is not installed")
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD])
    ended = tmp_path / "ended"
    (compiled.bundle / "hook_dispatch.py").write_text(
        f"import subprocess\nsubprocess.Popen(['sh', '-c', 'sleep 20; touch {ended}'])\n"
        "print('syn-hook-answer:{}')"
    )
    (hook,) = commands(compiled, Harness.CLAUDE, "pre-tool")
    # Reads both streams to their end, as a harness does.
    assert run_hook(hook, {}, compiled.workspace, shell) == ""
    assert not ended.exists()


def test_without_a_watchdog_the_guard_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD], ALLOW)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    assert "blocked" in (denial(Harness.CLAUDE, ask(compiled, Harness.CLAUDE)) or "")


@pytest.mark.parametrize(
    "verdict",
    [
        pytest.param('"decision": "deny", "decision": "allow"', id="two decisions"),
        pytest.param('"decision": "allow", "reason": 1', id="reason is not text"),
        pytest.param('"decision": "allow", "reason": NaN', id="NaN"),
        pytest.param('"decision": "allow", "reason": "\\xff"', id="not UTF-8"),
    ],
)
def test_an_ambiguous_verdict_blocks(tmp_path: Path, verdict: str) -> None:
    text = f'{{"schema": "apss.hook-verdict/v1", {verdict}}}'
    script = f"sys.stdout.buffer.write({text!r}.replace('\\\\xff', '\\xff').encode('latin-1'))"
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD], script)
    assert "could not check" in (denial(Harness.CLAUDE, ask(compiled, Harness.CLAUDE)) or "")


def test_a_guard_tool_that_hangs_blocks(tmp_path: Path) -> None:
    hook = GUARD | {"timeout_ms": 300}
    compiled = compile_for(tmp_path, Harness.CLAUDE, [hook], "time.sleep(60)")
    denied = denial(Harness.CLAUDE, ask(compiled, Harness.CLAUDE))
    assert denied == "guard could not check this call (no verdict within 0.3 s), so it is blocked"


def test_a_payload_the_dispatcher_cannot_read_blocks(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD], ALLOW)
    (hook,) = commands(compiled, Harness.CLAUDE, "pre-tool")
    assert denial(Harness.CLAUDE, run_hook(hook, {"tool": "renamed"}, compiled.workspace))


def test_a_renamed_shell_tool_is_still_guarded(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [GUARD], DENY)
    (hook,) = commands(compiled, Harness.CLAUDE, "pre-tool")
    payload = shell_payload(Harness.CLAUDE, "ls", compiled.workspace) | {"tool_name": "Shell2"}
    assert denial(Harness.CLAUDE, run_hook(hook, payload, compiled.workspace))


def test_a_hook_that_may_fail_open_does(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [CONTEXT], "sys.exit(3)")
    (hook,) = commands(compiled, Harness.CLAUDE, "post-tool")
    payload = shell_payload(Harness.CLAUDE, "ls", compiled.workspace)
    assert run_hook(hook, payload, compiled.workspace) == ""


def test_hook_tools_do_not_inherit_secrets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_TOKEN", "secret")
    script = f"if 'EXAMPLE_TOKEN' in os.environ:\n    {DENY}\nelse:\n    {ALLOW}"
    assert ask(compile_for(tmp_path, Harness.CLAUDE, [GUARD], script), Harness.CLAUDE) == ""


def test_a_child_the_tool_leaves_behind_is_killed(tmp_path: Path) -> None:
    pid_file = tmp_path / "pid"
    child = f"open({str(pid_file)!r}, 'w').write(str(subprocess.Popen(['sleep', '300']).pid))\n"
    assert ask(compile_for(tmp_path, Harness.CLAUDE, [GUARD], child + ALLOW), Harness.CLAUDE) == ""
    pid = int(pid_file.read_text())
    for _ in range(200):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail("the child outlived its hook")


# --- context -------------------------------------------------------------------

NOTE = 'print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "allow", "context": "hi"}))'


@pytest.mark.parametrize("harness", [Harness.CLAUDE, Harness.CODEX])
def test_post_tool_context(tmp_path: Path, harness: Harness) -> None:
    compiled = compile_for(tmp_path, harness, [CONTEXT], NOTE)
    (hook,) = commands(compiled, harness, "post-tool")
    out = run_hook(hook, shell_payload(harness, "ls", compiled.workspace), compiled.workspace)
    assert json.loads(out) == {
        "hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "[note] hi"}
    }


def test_agy_hands_post_tool_context_to_the_next_model_call_once(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.ANTIGRAVITY, [CONTEXT], NOTE)
    (hook,) = commands(compiled, Harness.ANTIGRAVITY, "post-tool")
    (drain,) = commands(compiled, Harness.ANTIGRAVITY, "PreInvocation")
    payload = shell_payload(Harness.ANTIGRAVITY, "ls", compiled.workspace)
    # Two parallel calls finish before the model is asked again.
    assert [run_hook(hook, payload, compiled.workspace) for _ in range(2)] == ["", ""]

    other: JsonObject = {"conversationId": "someone else"}
    assert run_hook(drain, other, compiled.workspace) == ""
    out = run_hook(drain, {"conversationId": "s1"}, compiled.workspace)
    assert json.loads(out) == {
        "injectSteps": [{"systemMessage": {"systemMessage": "[note] hi\n\n[note] hi"}}]
    }
    assert run_hook(drain, {"conversationId": "s1"}, compiled.workspace) == ""


# --- stop ----------------------------------------------------------------------


def _stop_payload(harness: Harness, continuing: bool) -> JsonObject:
    if harness is Harness.ANTIGRAVITY:
        return {
            "conversationId": "s1",
            "continuationActive": continuing,
            "terminationReason": "NO_TOOL_CALL",
        }
    return {"session_id": "s1", "stop_hook_active": continuing}


@every_harness
def test_a_stop_hook_asks_only_so_often(tmp_path: Path, harness: Harness) -> None:
    compiled = compile_for(tmp_path, harness, [STOP], DENY)
    (hook,) = commands(compiled, harness, "stop")
    outputs = [
        run_hook(hook, _stop_payload(harness, continuing), compiled.workspace)
        for continuing in (False, True, True)
    ]
    expected: dict[Harness, JsonObject] = {
        Harness.PI: {"continue": "finish: no"},
        Harness.ANTIGRAVITY: {"decision": "continue", "reason": "finish: no"},
    }
    answer = expected.get(harness, {"decision": "block", "reason": "finish: no"})
    assert [json.loads(o) if o else None for o in outputs] == [answer, answer, None]
    # A new turn of the same session gets its own count.
    assert run_hook(hook, _stop_payload(harness, False), compiled.workspace)


def test_a_stop_hook_that_lost_its_count_stops_asking(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [STOP], DENY)
    (hook,) = commands(compiled, Harness.CLAUDE, "stop")
    assert run_hook(hook, _stop_payload(Harness.CLAUDE, True), compiled.workspace) == ""


def test_a_nonsense_count_stops_the_asking(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.CLAUDE, [STOP], DENY)
    (hook,) = commands(compiled, Harness.CLAUDE, "stop")
    assert run_hook(hook, _stop_payload(Harness.CLAUDE, False), compiled.workspace)
    (count,) = compiled.state.glob("*.count")
    count.write_text("-100")
    assert run_hook(hook, _stop_payload(Harness.CLAUDE, True), compiled.workspace) == ""


def test_a_stop_hook_can_object_after_another_one_did(tmp_path: Path) -> None:
    script = f"if event['continuation'] or os.path.exists('late'):\n    {DENY}\nelse:\n    {ALLOW}"
    compiled = compile_for(tmp_path, Harness.CLAUDE, [STOP], script)
    (hook,) = commands(compiled, Harness.CLAUDE, "stop")
    assert run_hook(hook, _stop_payload(Harness.CLAUDE, False), compiled.workspace) == ""
    (compiled.workspace / "late").touch()
    assert run_hook(hook, _stop_payload(Harness.CLAUDE, True), compiled.workspace)


def test_agy_is_not_kept_going_after_an_error(tmp_path: Path) -> None:
    compiled = compile_for(tmp_path, Harness.ANTIGRAVITY, [STOP], DENY)
    (hook,) = commands(compiled, Harness.ANTIGRAVITY, "stop")
    payload = _stop_payload(Harness.ANTIGRAVITY, False) | {"terminationReason": "ERROR"}
    assert run_hook(hook, payload, compiled.workspace) == ""
