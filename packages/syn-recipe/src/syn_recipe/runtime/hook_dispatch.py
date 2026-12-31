"""Run recipe hooks for one harness event. Standard library only.

This file is COPIED into every compiled bundle and run by the harness inside the
workspace, where syn-recipe is not installed. It must not import anything else
from this package, and it must stay runnable on Python 3.11.

    python3 -I hook_dispatch.py --bundle DIR --state DIR --harness H --hook ID

stdin is the harness's own hook payload. stdout is ANSWER_MARK and then that harness's
own answer, or ``{}`` for "no objection". The shell wrapper that calls this file treats
any other result (non-zero exit, no mark) as a broken guard, so every path
that is not a real answer must exit non-zero or print a failure answer.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TypeAlias

# A PEP 695 alias would need Python 3.12 in the workspace image.
JsonValue: TypeAlias = "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"  # noqa: UP040
JsonObject: TypeAlias = "dict[str, JsonValue]"  # noqa: UP040

EVENT_SCHEMA = "apss.hook-event/v1"
VERDICT_SCHEMA = "apss.hook-verdict/v1"
# Starts every answer. The shell guard in adapters/base.py accepts nothing without it.
ANSWER_MARK = "syn-hook-answer:"
MAX_VERDICT_BYTES = 256 * 1024
MAX_CONTEXT_CHARS = 8000
# Only these reach a hook tool. A guard must not inherit the agent's secrets.
PASSED_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TZ")


class HookFailure(Exception):
    """The hook could not give a verdict. The hook's on_failure decides what happens."""


@dataclass(frozen=True)
class Hook:
    id: str
    event: str
    tools: tuple[str, ...]
    paths: tuple[str, ...]
    argv: tuple[str, ...]
    effect: str
    on_failure: str
    timeout_s: float
    max_continuations: int


@dataclass(frozen=True)
class Event:
    """One harness event in neutral terms."""

    event: str
    session: str
    cwd: str
    tool_kind: str | None = None
    tool_name: str = ""
    command: str | None = None
    paths: tuple[str, ...] = ()
    # True while the harness is already working on a continuation a stop hook asked for.
    continuing: bool = False
    # False when the turn ended for a reason a hook must not override (error, cancel).
    may_continue: bool = True
    # The harness named a tool this file does not know, so nobody can say what it does.
    unknown_tool: bool = False
    # The commit the agent started from, if whoever compiled the bundle knew it.
    base: str | None = None


@dataclass(frozen=True)
class Verdict:
    decision: str
    text: str


@dataclass(frozen=True)
class Answer:
    """What the hook decided, before it is put in the harness's words. Empty: no objection."""

    deny: str = ""
    context: str = ""
    keep_going: str = ""


# --- reading JSON without trusting its shape ---------------------------------


def as_object(value: JsonValue) -> JsonObject:
    return value if isinstance(value, dict) else {}


def as_text(value: JsonValue) -> str:
    return value if isinstance(value, str) else ""


def as_texts(value: JsonValue) -> tuple[str, ...]:
    return tuple(v for v in value if isinstance(v, str)) if isinstance(value, list) else ()


def _unique_keys(pairs: list[tuple[str, JsonValue]]) -> JsonObject:
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("duplicate key")
    return found


def _no_constant(name: str) -> JsonValue:
    raise ValueError(f"{name} is not JSON")


def parse_object(raw: bytes, what: str) -> JsonObject:
    """Strict: Python alone would keep the last of two keys, and accept NaN and bad UTF-8."""
    try:
        value: JsonValue = json.loads(
            raw.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_no_constant
        )
    except (ValueError, RecursionError) as err:
        raise HookFailure(f"{what} is not valid JSON") from err
    if not isinstance(value, dict):
        raise HookFailure(f"{what} is not a JSON object")
    return value


# --- harness payload -> Event -------------------------------------------------

_KINDS = {
    "claude": {
        "Bash": "shell",
        "Read": "read",
        "Grep": "read",
        "Glob": "read",
        "Write": "write",
        "Edit": "edit",
        "MultiEdit": "edit",
        "NotebookEdit": "edit",
    },
    "codex": {
        "Bash": "shell",
        "apply_patch": "edit",
        # What codex calls them for the model. Its hooks say "Bash".
        "shell": "shell",
        "shell_command": "shell",
        "exec_command": "shell",
        # Types into a command that runs.
        "write_stdin": "shell",
        "view_image": "read",
    },
    "antigravity": {
        "run_command": "shell",
        "send_command_input": "shell",
        "read_file": "read",
        "write_file": "write",
        "edit_file": "edit",
        # What agy's own init event calls them. Hooks have not been seen to get these.
        "view_file": "read",
        "list_dir": "read",
        "find_by_name": "read",
        "grep_search": "read",
        "write_to_file": "write",
        "replace_file_content": "edit",
        "multi_replace_file_content": "edit",
    },
    "pi": {
        "bash": "shell",
        "read": "read",
        "grep": "read",
        "find": "read",
        "ls": "read",
        "write": "write",
        "edit": "edit",
    },
}
# Tools that neither run a command nor touch a file of the workspace. A guard does not
# see them. It does see any other tool this file does not know.
_NO_GUARD_NEEDED = {
    "claude": {
        "Agent",
        "AskUserQuestion",
        "BashOutput",
        "EnterPlanMode",
        "ExitPlanMode",
        "KillShell",
        "Skill",
        "Task",
        "TaskCreate",
        "TaskGet",
        "TaskList",
        "TaskOutput",
        "TaskStop",
        "TaskUpdate",
        "TodoWrite",
        "ToolSearch",
        "WebFetch",
        "WebSearch",
    },
    "codex": {"update_plan", "web_search"},
    "antigravity": {
        "ask_question",
        "command_status",
        "finish",
        "read_url_content",
        "search_web",
        "wait",
    },
    "pi": set[str](),
}
_COMMAND_KEYS = ("command", "CommandLine")
_PATH_KEYS = ("file_path", "notebook_path", "Path", "path")
_PATCH_FILE = re.compile(r"^\*\*\* (?:Add|Update|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", re.M)


def tool_kind(harness: str, name: str, tool_input: JsonObject) -> str | None:
    """Name first, then shape.

    A harness can rename or add a tool in any release. A tool this table does not
    know, but that carries a command line, is still a shell: otherwise a rename
    would silently walk past every shell guard.
    """
    known = _KINDS[harness].get(name)
    if known:
        return known
    if name.startswith(("mcp__", "mcp_")) or "mcp" in name.split("_"):
        return "mcp"
    if any(as_text(tool_input.get(k)) for k in _COMMAND_KEYS):
        return "shell"
    return None


def is_unknown(harness: str, name: str) -> bool:
    """Whether the kind of this tool is a guess: from its shape, or none at all."""
    # Pi has no MCP of its own: an extension may give its tool any name, this one too.
    is_mcp = name.startswith("mcp__") and harness != "pi"
    return not (is_mcp or name in _KINDS[harness] or name in _NO_GUARD_NEEDED[harness])


def tool_event(harness: str, base: Event, name: str, tool_input: JsonObject) -> Event:
    kind = tool_kind(harness, name, tool_input)
    unknown = is_unknown(harness, name)
    command = next((t for k in _COMMAND_KEYS if (t := as_text(tool_input.get(k)))), None)
    paths = tuple(t for k in _PATH_KEYS if (t := as_text(tool_input.get(k))))
    if name == "apply_patch":
        lines = "\n".join((command or "").splitlines())
        paths = tuple(a or b for a, b in _PATCH_FILE.findall(lines))
        command = None
    return Event(
        event=base.event,
        session=base.session,
        cwd=base.cwd,
        tool_kind=kind,
        tool_name=name,
        command=command if kind == "shell" else None,
        paths=paths if kind != "shell" or unknown else (),
        unknown_tool=unknown,
    )


def read_event(harness: str, event: str, payload: JsonObject) -> Event:
    if harness == "antigravity":
        base = Event(
            event=event,
            session=as_text(payload.get("conversationId")),
            cwd=as_text(payload.get("cwd")),
            continuing=payload.get("continuationActive") is True,
            may_continue=payload.get("terminationReason") in (None, "", "NO_TOOL_CALL"),
        )
        call = as_object(payload.get("toolCall"))
        name, tool_input = as_text(call.get("name")), as_object(call.get("args"))
    else:
        base = Event(
            event=event,
            session=as_text(payload.get("session_id")),
            cwd=as_text(payload.get("cwd")),
            continuing=payload.get("stop_hook_active") is True,
        )
        name, tool_input = as_text(payload.get("tool_name")), as_object(payload.get("tool_input"))
    if event not in ("pre-tool", "post-tool"):
        return base
    if not name:
        raise HookFailure("the harness payload names no tool")
    return tool_event(harness, base, name, tool_input)


# --- matching -----------------------------------------------------------------


def _letters(text: str) -> list[str]:
    """Each letter with its accents, without case or Unicode form.

    One can become several: \u00df is "ss". Accents stay with their letter, because Unicode
    may order them differently in two spellings of the same name.
    """
    letters: list[str] = []
    for c in unicodedata.normalize("NFC", text):
        if letters and letters[-1] != "/" and unicodedata.combining(c):
            letters[-1] += c
        else:
            letters.append(c)
    return [
        unicodedata.normalize("NFD", unicodedata.normalize("NFD", letter).casefold())
        for letter in letters
    ]


def path_matches(pattern: str, path: str) -> bool:
    """``**/`` is any depth, ``*`` and ``?`` stay inside one path segment.

    Letter case is ignored everywhere. On macOS ``GENERATED/a`` can be the same file as
    ``generated/a``, and a guard that looks twice is better than one that is walked past.
    """
    # NUL, which no path contains, marks where a letter of the real path starts. So a
    # wildcard takes whole letters, and a literal may join or split them.
    marked = "".join("\0" + letter for letter in _letters(path))
    end = r"(?=\0|\Z)"
    one, any_one = rf"\0[^/\0]+{end}", rf"\0[^\0]+{end}"
    wildcards = {
        "**/": rf"(?:(?:{one})+\0/)*",
        "**": f"(?:{any_one})*",
        "*": f"(?:{one})*",
        "?": one,
    }
    out = ""
    for part in re.split(r"(\*\*/|\*\*|\*|\?)", pattern):
        if part in wildcards:
            out += wildcards[part]
        elif part:
            out += r"\0" + r"\0?".join(re.escape(c) for c in "".join(_letters(part))) + end
    return re.fullmatch(out, marked) is not None


def workspace_paths(workspace: str, cwd: str, path: str) -> set[str]:
    """The path relative to the workspace, as written and with symlinks resolved."""
    absolute = os.path.join(workspace, cwd, path)  # noqa: PTH118
    pairs = (
        (os.path.normpath(workspace), os.path.normpath(absolute)),
        # Resolved from the path as given: "link/.." is not where normpath says it is.
        (os.path.realpath(workspace), os.path.realpath(absolute)),
    )
    return {found for root, target in pairs if (found := _below(root, target)) is not None}


def _below(root: str, target: str) -> str | None:
    """``target`` relative to ``root``, or None if it is elsewhere.

    The folder names are compared without case or Unicode form: on macOS "/W/a" can be
    inside "/w". The rest is kept as written, for the patterns to match.
    """
    above, parts = ([n for n in p.split("/") if n] for p in (root, target))
    here = "/".join(parts[: len(above)])
    same = "".join(_letters(here)) == "".join(_letters("/".join(above)))
    return unicodedata.normalize("NFC", "/".join(parts[len(above) :]) or ".") if same else None


def _covers_path(hook: Hook, event: Event, workspace: str) -> bool:
    if not hook.paths or event.tool_kind == "shell":
        return True
    if not event.paths:
        # A file tool whose path we cannot read. A blocking guard must look at it.
        return hook.on_failure == "deny"
    return any(
        path_matches(pattern, candidate)
        for path in event.paths
        for candidate in workspace_paths(workspace, event.cwd, path)
        for pattern in hook.paths
    )


def matches(hook: Hook, event: Event, workspace: str) -> bool:
    if hook.event != event.event:
        return False
    if not hook.tools:
        return True
    # One patch can add and change files, so codex reports both as "edit".
    also_writes = event.tool_name == "apply_patch" and "write" in hook.tools
    if event.unknown_tool and hook.on_failure == "deny":
        # It could be the very thing this guard is for, under a new name.
        return True
    if event.tool_kind not in hook.tools and not also_writes:
        return False
    return _covers_path(hook, event, workspace)


# --- running a hook tool ------------------------------------------------------


def kill_group(process: subprocess.Popen[bytes]) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(process.pid, signal.SIGKILL)


def run_tool(hook: Hook, event: Event, workspace: str, continuation: int) -> Verdict:
    tool: JsonObject | None = None
    if event.tool_kind or event.tool_name:
        tool = {
            "kind": event.tool_kind,
            "name": event.tool_name,
            "command": event.command,
            "paths": list(event.paths),
        }
    request: JsonObject = {
        "schema": EVENT_SCHEMA,
        "hook": hook.id,
        "event": event.event,
        "workspace": workspace,
        "cwd": event.cwd,
        "base": event.base,
        "tool": tool,
        "continuation": continuation,
    }
    env = {k: os.environ[k] for k in PASSED_ENV if k in os.environ}
    # A file, not a pipe: a child the tool leaves behind would hold a pipe open, and a
    # verdict already given would then be thrown away at the deadline.
    with tempfile.TemporaryFile() as out:
        try:
            process = subprocess.Popen(
                hook.argv,
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=subprocess.DEVNULL,
                cwd=workspace,
                env=env,
                start_new_session=True,
            )
        except OSError as err:
            raise HookFailure(f"cannot start {hook.argv[0]}: {err.strerror}") from err
        try:
            process.communicate(json.dumps(request).encode(), timeout=hook.timeout_s)
        except subprocess.TimeoutExpired as err:
            raise HookFailure(f"no verdict within {hook.timeout_s:g} s") from err
        finally:
            # Also when the tool exited: a child it left behind must not outlive the hook.
            kill_group(process)
            process.wait()
        if process.returncode != 0:
            raise HookFailure(f"exited {process.returncode}")
        out.seek(0)
        return read_verdict(out.read(MAX_VERDICT_BYTES + 1))


def read_verdict(out: bytes) -> Verdict:
    if len(out) > MAX_VERDICT_BYTES:
        raise HookFailure("verdict is too large")
    verdict = parse_object(out, "verdict")
    unknown = set(verdict) - {"schema", "decision", "reason", "context"}
    if unknown or verdict.get("schema") != VERDICT_SCHEMA:
        raise HookFailure("verdict does not follow " + VERDICT_SCHEMA)
    decision = as_text(verdict.get("decision"))
    if decision not in ("allow", "deny"):
        raise HookFailure("verdict decision is not allow or deny")
    if not all(isinstance(verdict.get(k, ""), str) for k in ("reason", "context")):
        raise HookFailure("verdict reason or context is not text")
    text = as_text(verdict.get("context")) or as_text(verdict.get("reason"))
    return Verdict(decision, text[:MAX_CONTEXT_CHARS])


# --- deciding -----------------------------------------------------------------


class State:
    """Small files the hooks of one run share. Losing them never blocks the agent."""

    def __init__(self, root: Path, session: str) -> None:
        self.root = root
        self.key = hashlib.sha256(session.encode()).hexdigest()[:24]

    def continuations(self, hook: Hook, continuing: bool) -> int:
        path = self.root / f"{self.key}.{hook.id}.count"
        if not continuing:
            return 0
        try:
            count = int(path.read_text())
        except (OSError, ValueError):
            count = -1
        # A continuation is running and we cannot tell how many came before: stop asking.
        return count if count >= 0 else hook.max_continuations

    def set_continuations(self, hook: Hook, count: int) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / f"{self.key}.{hook.id}.count").write_text(str(count))

    def queue(self, text: str) -> None:
        """Keep context until the harness next lets us add some."""
        self.root.mkdir(parents=True, exist_ok=True)
        name = f"{self.key}.{time.time_ns():020d}.{uuid.uuid4().hex}"
        draft = self.root / f"{name}.draft"
        draft.write_text(text)
        draft.rename(self.root / f"{name}.context")

    def drain(self) -> str:
        found: list[str] = []
        for path in sorted(self.root.glob(f"{self.key}.*.context")):
            mine = path.with_suffix(".taken")
            try:
                path.rename(mine)
                found.append(mine.read_text())
                mine.unlink()
            except OSError:
                continue
        return "\n\n".join(found)

    def log(self, hook: Hook, event: Event, outcome: str, started: float) -> None:
        line: JsonObject = {
            "hook": hook.id,
            "event": event.event,
            "tool": event.tool_name,
            "outcome": outcome,
            "ms": round((time.monotonic() - started) * 1000),
        }
        with contextlib.suppress(OSError):
            self.root.mkdir(parents=True, exist_ok=True)
            with (self.root / "hooks.jsonl").open("a") as f:
                f.write(json.dumps(line) + "\n")


def decide(hook: Hook, event: Event, workspace: str, state: State) -> Answer:
    if not matches(hook, event, workspace):
        return Answer()
    started = time.monotonic()
    count = 0
    if hook.effect == "continue":
        count = state.continuations(hook, event.continuing)
        if not event.may_continue or count >= hook.max_continuations:
            state.log(hook, event, "limit", started)
            return Answer()
        # Also when this hook is content: another one may cause the next continuation.
        state.set_continuations(hook, count)
    try:
        verdict = run_tool(hook, event, workspace, count)
    except HookFailure as err:
        state.log(hook, event, f"failed: {err}", started)
        print(f"hook {hook.id} failed: {err}", file=sys.stderr)
        refusal = f"{hook.id} could not check this call ({err}), so it is blocked"
        return Answer(deny=refusal if hook.on_failure == "deny" else "")
    state.log(hook, event, verdict.decision, started)
    answer = answer_for(hook, verdict)
    if answer.keep_going:
        state.set_continuations(hook, count + 1)
    return answer


def answer_for(hook: Hook, verdict: Verdict) -> Answer:
    if hook.effect == "context":
        return Answer(context=f"[{hook.id}] {verdict.text}" if verdict.text else "")
    if verdict.decision == "allow":
        return Answer()
    refusal = f"{hook.id}: {verdict.text or 'refused'}"
    return Answer(deny=refusal) if hook.effect == "block" else Answer(keep_going=refusal)


# --- Answer -> harness output -------------------------------------------------

_HOOK_EVENT_NAMES = {
    "session-start": "SessionStart",
    "pre-tool": "PreToolUse",
    "post-tool": "PostToolUse",
}


def render(harness: str, event: str, answer: Answer, state: State) -> JsonObject:
    if answer == Answer():
        return {}
    if harness == "pi":
        return render_pi(answer)
    if harness == "antigravity":
        return render_antigravity(event, answer, state)
    return render_claude(event, answer)


def render_pi(answer: Answer) -> JsonObject:
    """For pi_extension.ts, which turns it into Pi's own return values."""
    said = {"deny": answer.deny, "context": answer.context, "continue": answer.keep_going}
    return {key: text for key, text in said.items() if text}


def render_antigravity(event: str, answer: Answer, state: State) -> JsonObject:
    if answer.deny:
        return {"decision": "deny", "reason": answer.deny}
    if answer.keep_going:
        return {"decision": "continue", "reason": answer.keep_going}
    if event == "post-tool":
        # PostToolUse can only REPLACE a result here. Hand the text to the next
        # PreInvocation, which runs before the model sees that result.
        state.queue(answer.context)
        return {}
    return {"injectSteps": [{"systemMessage": {"systemMessage": answer.context}}]}


def render_claude(event: str, answer: Answer) -> JsonObject:
    """Claude Code, and Codex, which took over the same format."""
    if answer.keep_going:
        return {"decision": "block", "reason": answer.keep_going}
    specific: JsonObject = {"hookEventName": _HOOK_EVENT_NAMES[event]}
    if answer.deny:
        specific["permissionDecision"] = "deny"
        specific["permissionDecisionReason"] = answer.deny
    else:
        specific["additionalContext"] = answer.context
    return {"hookSpecificOutput": specific}


# --- entry point --------------------------------------------------------------


def load_hooks(bundle: Path) -> tuple[str, str | None, list[Hook]]:
    doc = parse_object((bundle / "hooks.json").read_bytes(), "hooks.json")
    hooks: list[Hook] = []
    raw = doc.get("hooks")
    for item in raw if isinstance(raw, list) else []:
        h = as_object(item)
        timeout, limit = h["timeout_s"], h["max_continuations"]
        if not isinstance(timeout, (int, float)) or not isinstance(limit, int):
            raise HookFailure("hooks.json is malformed")
        hooks.append(
            Hook(
                id=as_text(h["id"]),
                event=as_text(h["event"]),
                tools=as_texts(h["tools"]),
                paths=as_texts(h["paths"]),
                argv=tuple(
                    a.replace("{bundle}", str(bundle)) if i == 0 or a.startswith("{bundle}") else a
                    for i, a in enumerate(as_texts(h["argv"]))
                ),
                effect=as_text(h["effect"]),
                on_failure=as_text(h["on_failure"]),
                timeout_s=float(timeout),
                max_continuations=limit,
            )
        )
    return as_text(doc["workspace"]), as_text(doc["base"]) or None, hooks


def emit(answer: JsonObject) -> None:
    """Print once, at the very end: a partial answer must never look like a whole one."""
    print(ANSWER_MARK + json.dumps(answer))


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--bundle", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--harness", choices=sorted(_KINDS), required=True)
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--hook")
    what.add_argument("--drain", action="store_true")
    args = parser.parse_args(argv)

    payload = parse_object(sys.stdin.buffer.read(), "the harness payload")
    if args.drain:
        # A model call is about to start: hand over what post-tool hooks queued.
        waiting = State(args.state, as_text(payload.get("conversationId")))
        answer = Answer(context=waiting.drain())
        emit(render(args.harness, "session-start", answer, waiting))
        return 0

    workspace, base, all_hooks = load_hooks(args.bundle)
    hook = next((h for h in all_hooks if h.id == args.hook), None)
    if hook is None:
        raise HookFailure(f"no hook {args.hook} in this bundle")
    event = replace(read_event(args.harness, hook.event, payload), base=base)
    state = State(args.state, event.session)
    answer = decide(hook, event, workspace, state)
    emit(render(args.harness, event.event, answer, state))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except (HookFailure, OSError, KeyError, ValueError) as err:
        print(f"hook dispatch failed: {err}", file=sys.stderr)
        sys.exit(70)
