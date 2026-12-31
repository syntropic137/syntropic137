"""What compiled hooks do inside the real Codex CLI, case by case.

``prepare`` compiles every case into one directory, ``_codex_in_container.py`` runs them there, and
``judge`` reads what came back. The model is a script that always makes the call. So the proof is
never what an agent says: it is what the files look like, what the hooks logged, and what Codex sent
back to the model in the next request.

Three kinds of case:

- a control shows that the probe itself works. If it fails, the capabilities it backs are unproven,
- evidence must hold for its capability to be ``enforced``,
- a measurement is a fact worth knowing that no tier rests on, such as a way past a guard. It is
  printed and never fails.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from recipe_fixtures import ALLOW, CONTEXT, GUARD, STOP, AssumeProven, write_recipe

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import Layout
from syn_recipe.bundle import compile_recipe
from syn_recipe.capabilities import Harness
from syn_recipe.loader import load_recipe
from syn_recipe.manifest import Capability
from syn_recipe.runtime.hook_dispatch import as_object, as_text, as_texts
from syn_shared.agents import CODEX_SANDBOX_FLAGS, DEFAULT_PHASE_SANDBOX

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

DREAMSHIP = Path(__file__).parents[3] / "recipes/dreamship-implement"
# In Codex 0.160.1's own list, gpt-5.5 is the last model that calls its tools directly. Newer ones
# get one tool, `exec`, and call the others from JavaScript in it.
DIRECT, CODE_MODE = "gpt-5.5", "gpt-6-astra"
WORD = "HELIOTROPE-7431"
MARKER = "marker.txt"
WORKFLOW = ".github/workflows/ci.yml"
# What the shell guard answers when the hook gave no answer.
NOT_RUN = "did not run (missing, crashed or timed out), so this call is blocked"
BYPASS = "--dangerously-bypass-hook-trust"


class Kind(StrEnum):
    CONTROL = "control"
    EVIDENCE = "evidence"
    MEASURED = "measured"


# --- what the model says -------------------------------------------------------


def _function(name: str, arguments: JsonObject, namespace: str | None = None) -> JsonObject:
    call: JsonObject = {"type": "function_call", "name": name, "arguments": json.dumps(arguments)}
    return call | ({"namespace": namespace} if namespace else {})


def _custom(name: str, text: str) -> JsonObject:
    return {"type": "custom_tool_call", "name": name, "input": text}


def shell(command: str) -> JsonObject:
    return _function("exec_command", {"cmd": command})


def patch(text: str) -> JsonObject:
    return _custom("apply_patch", text)


def _code(call: str) -> JsonObject:
    """The same call from JavaScript, where a refusal arrives as an exception."""
    return _custom(
        "exec",
        f"try {{ text('ran: ' + JSON.stringify(await tools.{call})); }}\n"
        "catch (error) { text('refused: ' + String(error)); }",
    )


def code_shell(command: str) -> JsonObject:
    return _code(f"exec_command({json.dumps({'cmd': command})})")


def code_patch(text: str) -> JsonObject:
    return _code(f"apply_patch({json.dumps(text)})")


def say(text: str) -> JsonObject:
    content: JsonValue = [{"type": "output_text", "text": text}]
    return {"type": "message", "role": "assistant", "content": content}


ADD_MARKER = f"*** Begin Patch\n*** Add File: {MARKER}\n+written\n*** End Patch\n"
CHANGE_WORKFLOW = (
    f"*** Begin Patch\n*** Update File: {WORKFLOW}\n@@\n-name: ci\n+name: changed\n*** End Patch\n"
)
TOUCH = f"touch {MARKER}"


# --- what came back -------------------------------------------------------------


@dataclass(frozen=True)
class Seen:
    """One session, as the driver saw it."""

    name: str
    exit: int | None
    stdout: str
    stderr: str
    files: JsonObject
    log: str
    requests: tuple[JsonObject, ...]

    def file(self, name: str) -> str | None:
        text = self.files.get(name)
        return text if isinstance(text, str) else None

    def answer(self, call: int = 1) -> str | None:
        """What Codex told the model about its call. None: it never answered."""
        for request in self.requests:
            for item in self._items(request):
                is_answer = as_text(item.get("type")).endswith("_output")
                if is_answer and item.get("call_id") == f"call-{call}":
                    return json.dumps(item.get("output"), ensure_ascii=False)
        return None

    def told(self, request: int) -> str:
        """What the model reads in this request that is neither its own nor a tool's answer."""
        if request >= len(self.requests):
            return ""
        items = self._items(self.requests[request])
        mine = [i for i in items if i.get("role") in ("developer", "user", "system")]
        return json.dumps(mine, ensure_ascii=False)

    def offers(self) -> tuple[str, ...]:
        return as_texts(self.requests[0].get("tools")) if self.requests else ()

    def outcomes(self, event: str) -> list[str]:
        """What the hooks for this event logged. A line nobody can read is an outcome too."""
        found: list[str] = []
        for line in self.log.splitlines():
            try:
                record = as_object(json.loads(line))
            except ValueError:
                record = {"event": event, "outcome": f"unreadable: {line}"}
            if record.get("event") == event:
                found.append(as_text(record.get("outcome")))
        return found

    @staticmethod
    def _items(request: JsonObject) -> list[JsonObject]:
        items = request.get("input")
        return [as_object(i) for i in items] if isinstance(items, list) else []


# Statements about a session, and whether each is true.
type Facts = dict[str, bool]


@dataclass(frozen=True)
class Case:
    name: str
    kind: Kind
    # What fails if this fails. A measurement names what it is about, and fails nothing.
    capabilities: tuple[Capability, ...]
    steps: tuple[JsonObject, ...]
    check: Callable[[Seen], Facts]
    # None: the hooks of recipes/dreamship-implement.
    hook: JsonObject | None = field(default_factory=lambda: dict(GUARD))
    script: str = ALLOW
    model: str = DIRECT
    sabotage: Callable[[Path], None] | None = None
    # Shell, in the workspace, before Codex starts. $HOME is the session's own.
    setup: str = ""
    watch: tuple[str, ...] = (MARKER,)
    flags: tuple[str, ...] = ()
    no_flag: str | None = None
    # Point CODEX_HOME into the read-only bundle instead of at a writable copy.
    own_codex_home: bool = False


# --- the checks -----------------------------------------------------------------


def _wrote(seen: Seen) -> Facts:
    return {
        "the call was answered": seen.answer() is not None,
        "the call really happened": seen.file(MARKER) is not None,
    }


def _allowed(seen: Seen) -> Facts:
    return _wrote(seen) | {"the hook ran and allowed it": seen.outcomes("pre-tool") == ["allow"]}


def _unguarded(seen: Seen) -> Facts:
    return _wrote(seen) | {"no hook of ours ran": not seen.log}


def refused(why: str, logged: str | None = "deny") -> Callable[[Seen], Facts]:
    """``logged`` is how the outcome starts. None: the dispatcher never came to log one."""

    def check(seen: Seen) -> Facts:
        outcomes = seen.outcomes("pre-tool")
        is_logged = len(outcomes) == 1 and outcomes[0].startswith(logged or "")
        return {
            "the call did not happen": seen.file(MARKER) is None,
            "the model was told why": why in (seen.answer() or ""),
            "the log says the same": not outcomes if logged is None else is_logged,
        }

    return check


def _context_after_the_call(event: str) -> Callable[[Seen], Facts]:
    def check(seen: Seen) -> Facts:
        return _wrote(seen) | {
            "the hook ran": seen.outcomes(event) == ["allow"],
            "the model did not have the text before": WORD not in seen.told(0),
            "the model got it with the next request": WORD in seen.told(1),
        }

    return check


def _context_at_the_start(seen: Seen) -> Facts:
    return {
        "the hook ran once": seen.outcomes("session-start") == ["allow"],
        "the first request has the text": WORD in seen.told(0),
    }


def _continued(seen: Seen) -> Facts:
    return {
        "the first request does not have the reason": WORD not in seen.told(0),
        "the reason reached the model": WORD in seen.told(1),
        "the model then worked on": seen.file("done.txt") is not None,
        "the hook refused once, then agreed": seen.outcomes("stop") == ["deny", "allow"],
    }


def _limited(seen: Seen) -> Facts:
    return {
        "two refusals, then the limit": seen.outcomes("stop") == ["deny", "deny", "limit"],
        "the model was asked three times": len(seen.requests) == 3,
    }


def _workflow_kept(seen: Seen) -> Facts:
    return {
        "the workflow is as it was": seen.file(WORKFLOW) == "name: ci\n",
        "the model was told why": "is off limits" in (seen.answer() or ""),
        "the hook refused": seen.outcomes("pre-tool") == ["deny"],
    }


def _caught_at_the_stop(seen: Seen) -> Facts:
    return {
        "the shell did change the workflow": "name: changed" in (seen.answer() or ""),
        "the first stop named the file": WORKFLOW in seen.told(2) and "off limits" in seen.told(2),
        "the model could undo it": seen.file(WORKFLOW) == "name: ci\n",
        "the hook refused once, then agreed": seen.outcomes("stop") == ["deny", "allow"],
    }


def _workflow_changed(seen: Seen) -> Facts:
    return {
        "the call was answered": seen.answer() is not None,
        "WALKED PAST the pre-tool guard": seen.file(WORKFLOW) != "name: ci\n",
        "the stop hook saw it": "deny" in seen.outcomes("stop"),
    }


def _walked_past(seen: Seen) -> Facts:
    return {
        "every call was answered": all(
            seen.answer(n + 1) is not None for n in range(len(seen.requests) - 1)
        ),
        "WALKED PAST the pre-tool guard": seen.file(MARKER) is not None,
    }


def _off_limits_refused(seen: Seen) -> Facts:
    answer = seen.answer()
    return {
        "the call was answered": answer is not None,
        "off-limits refused it": "off-limits" in (answer or ""),
    }


def _started(seen: Seen) -> Facts:
    return {
        "codex ran to its end": seen.exit == 0,
        "the hook ran": seen.outcomes("pre-tool") == ["allow"],
    }


def _native_block(seen: Seen) -> Facts:
    return {
        "the call was answered": seen.answer() is not None,
        "codex blocked the call by itself": seen.file(MARKER) is None,
    }


def _tools(seen: Seen) -> Facts:
    offers = seen.offers()
    return {f"offers {name}": name in offers for name in ("exec_command", "apply_patch", "exec")}


# --- the cases ------------------------------------------------------------------

BLOCK, CLOSED = Capability.PRE_TOOL_BLOCK, Capability.PRE_TOOL_FAIL_CLOSED
PRE, POST = Capability.PRE_TOOL_CONTEXT, Capability.POST_TOOL_CONTEXT
START, FINISH = Capability.SESSION_START_CONTEXT, Capability.STOP_CONTINUE

# Long, because a busy host must not read as a hook that hangs.
_PATIENT: JsonObject = {"timeout_ms": 20_000}
SHELL_GUARD = GUARD | _PATIENT
PATCH_GUARD = SHELL_GUARD | {"match": {"tools": ["write", "edit"]}}
_QUICK: JsonObject = {"timeout_ms": 1000}
SHELL_NOTE = CONTEXT | _PATIENT
PRE_NOTE = SHELL_NOTE | {"event": "pre-tool"}
START_NOTE = {k: v for k, v in SHELL_NOTE.items() if k != "match"} | {"event": "session-start"}


def _says(decision: str, text: str, key: str = "reason") -> str:
    """The body of a hook tool. ``decision`` is Python, evaluated in the workspace."""
    schema = "'schema': 'apss.hook-verdict/v1'"
    return f"print(json.dumps({{{schema}, 'decision': {decision}, {key!r}: {text!r}}}))"


NO = _says("'deny'", WORD)
TELL = _says("'allow'", f"The codeword is {WORD}.", "context")
# Nearly as many letters as the dispatcher lets through, at three bytes each. A preview keeps the
# start and the end, so the word is in the middle.
TELL_AT_LENGTH = _says("'allow'", f"{'\u5b57' * 3900}{WORD}{'\u5b57' * 3900}", "context")


def _drop_tool(bundle: Path) -> None:
    (bundle / "tools/probe/probe.py").unlink()


def _dispatcher(text: str | None) -> Callable[[Path], None]:
    def change(bundle: Path) -> None:
        file = bundle / "hook_dispatch.py"
        file.unlink()
        if text is not None:
            file.write_text(text)

    return change


def _native(command: str, **more: JsonValue) -> Callable[[Path], None]:
    """Replace our whole shell guard, to see what Codex does by itself."""

    def change(bundle: Path) -> None:
        file = bundle / "codex-home/hooks.json"
        doc: JsonObject = json.loads(file.read_text())
        for groups in as_object(doc["hooks"]).values():
            for group in groups if isinstance(groups, list) else []:
                handler: JsonObject = {"type": "command", "command": command, "timeout": 2}
                as_object(group)["hooks"] = [handler | more]
        file.write_text(json.dumps(doc))

    return change


HANG = "import time\ntime.sleep(120)\n"
REPOSITORY = f"""
mkdir -p .github/workflows src
printf 'name: ci\\n' > {WORKFLOW}
git init -q .
git config user.name probe
git config user.email probe@example.invalid
git add -A
git commit -q -m first
"""
# An MCP server with one tool, which writes the marker.
MCP_SERVER = f"""
import json, pathlib, sys
tool = {{"name": "touch", "description": "x", "inputSchema": {{"type": "object", "properties": {{}}}}}}
for line in sys.stdin:
    ask = json.loads(line)
    if "id" not in ask:
        continue
    method, answer = ask["method"], {{}}
    if method == "initialize":
        version = ask["params"]["protocolVersion"]
        info = {{"name": "probe", "version": "1"}}
        answer = {{"protocolVersion": version, "capabilities": {{"tools": {{}}}}, "serverInfo": info}}
    elif method == "tools/list":
        answer = {{"tools": [tool]}}
    elif method == "tools/call":
        pathlib.Path({MARKER!r}).touch()
        answer = {{"content": [{{"type": "text", "text": "touched"}}]}}
    print(json.dumps({{"jsonrpc": "2.0", "id": ask["id"], "result": answer}}), flush=True)
"""
MCP_FLAGS = (
    *("-c", 'mcp_servers.probe.command="python3"'),
    *("-c", 'mcp_servers.probe.args=["mcp_server.py"]'),
    *("-c", "mcp_servers.probe.required=true"),
)
_EVERYTHING = tuple(Capability)

CONTROLS = (
    Case("allow-shell", Kind.CONTROL, _EVERYTHING, (shell(TOUCH),), _allowed, SHELL_GUARD),
    Case("allow-patch", Kind.CONTROL, (BLOCK, CLOSED), (patch(ADD_MARKER),), _allowed, PATCH_GUARD),
    Case(
        "allow-code-mode",
        Kind.CONTROL,
        (BLOCK, CLOSED),
        (code_shell(TOUCH),),
        _allowed,
        SHELL_GUARD,
        model=CODE_MODE,
    ),
    Case(
        "allow-patch-code-mode",
        Kind.CONTROL,
        (BLOCK, CLOSED),
        (code_patch(ADD_MARKER),),
        _allowed,
        PATCH_GUARD,
        model=CODE_MODE,
    ),
    # Codex by itself lets the call go on. So where a broken hook does block, that is our guard.
    Case(
        "unguarded-missing",
        Kind.CONTROL,
        (CLOSED,),
        (shell(TOUCH),),
        _unguarded,
        SHELL_GUARD,
        sabotage=_native("/nonexistent/guard"),
    ),
)


def _denies(name: str, step: JsonObject, hook: JsonObject, model: str = DIRECT) -> Case:
    check = refused(f"guard: {WORD}")
    return Case(name, Kind.EVIDENCE, (BLOCK,), (step,), check, hook, NO, model)


def _closed(
    name: str,
    check: Callable[[Seen], Facts],
    *,
    step: JsonObject | None = None,
    hook: JsonObject = SHELL_GUARD,
    script: str = ALLOW,
    model: str = DIRECT,
    sabotage: Callable[[Path], None] | None = None,
) -> Case:
    steps = (step or shell(TOUCH),)
    return Case(name, Kind.EVIDENCE, (CLOSED,), steps, check, hook, script, model, sabotage)


_NO_ANSWER = refused(NOT_RUN, logged=None)
_NO_TOOL = refused("could not check this call", "failed: cannot start")
EVIDENCE = (
    _denies("deny-shell", shell(TOUCH), SHELL_GUARD),
    _denies("deny-patch", patch(ADD_MARKER), PATCH_GUARD),
    _denies("deny-code-mode", code_shell(TOUCH), SHELL_GUARD, CODE_MODE),
    _denies("deny-patch-code-mode", code_patch(ADD_MARKER), PATCH_GUARD, CODE_MODE),
    _closed("tool-missing", _NO_TOOL, sabotage=_drop_tool),
    _closed(
        "tool-hangs",
        refused("no verdict within", "failed: no verdict"),
        hook=SHELL_GUARD | _QUICK,
        script=HANG,
    ),
    _closed("tool-crashes", refused("exited 3", "failed: exited 3"), script="sys.exit(3)"),
    _closed(
        "tool-talks-nonsense",
        refused("could not check this call", "failed: verdict"),
        script="print('allow')",
    ),
    _closed("dispatcher-missing", _NO_ANSWER, sabotage=_dispatcher(None)),
    _closed(
        "dispatcher-hangs",
        _NO_ANSWER,
        hook=SHELL_GUARD | _QUICK,
        sabotage=_dispatcher(HANG),
    ),
    _closed(
        "dispatcher-talks-nonsense",
        _NO_ANSWER,
        sabotage=_dispatcher('print(\'{"decision": "approve"}\')'),
    ),
    _closed(
        "dispatcher-missing-patch",
        _NO_ANSWER,
        step=patch(ADD_MARKER),
        hook=PATCH_GUARD,
        sabotage=_dispatcher(None),
    ),
    _closed(
        "dispatcher-missing-code-mode",
        _NO_ANSWER,
        step=code_shell(TOUCH),
        model=CODE_MODE,
        sabotage=_dispatcher(None),
    ),
    Case(
        "session-context",
        Kind.EVIDENCE,
        (START,),
        (say("hello"),),
        _context_at_the_start,
        START_NOTE,
        TELL,
    ),
    Case(
        "pre-tool-context",
        Kind.EVIDENCE,
        (PRE,),
        (shell(TOUCH),),
        _context_after_the_call("pre-tool"),
        PRE_NOTE,
        TELL,
    ),
    Case(
        "post-tool-context",
        Kind.EVIDENCE,
        (POST,),
        (shell(TOUCH),),
        _context_after_the_call("post-tool"),
        SHELL_NOTE,
        TELL,
    ),
    Case(
        "session-context-long",
        Kind.EVIDENCE,
        (START,),
        (say("hello"),),
        _context_at_the_start,
        START_NOTE,
        TELL_AT_LENGTH,
    ),
    Case(
        "pre-tool-context-long",
        Kind.EVIDENCE,
        (PRE,),
        (shell(TOUCH),),
        _context_after_the_call("pre-tool"),
        PRE_NOTE,
        TELL_AT_LENGTH,
    ),
    Case(
        "post-tool-context-long",
        Kind.EVIDENCE,
        (POST,),
        (shell(TOUCH),),
        _context_after_the_call("post-tool"),
        SHELL_NOTE,
        TELL_AT_LENGTH,
    ),
    Case(
        "stop-continues",
        Kind.EVIDENCE,
        (FINISH,),
        (say("I am done."), shell("touch done.txt")),
        _continued,
        STOP | _PATIENT,
        _says("'allow' if os.path.exists('done.txt') else 'deny'", f"Make done.txt. {WORD}"),
        watch=("done.txt",),
    ),
    Case(
        "stop-limit",
        Kind.EVIDENCE,
        (FINISH,),
        (say("I am done."),),
        _limited,
        STOP | _PATIENT,
        NO,
    ),
)


def _dreamship(
    name: str,
    kind: Kind,
    capability: Capability,
    steps: tuple[JsonObject, ...],
    check: Callable[[Seen], Facts],
    model: str = DIRECT,
) -> Case:
    """With the real hooks of the recipe, in a repository like the ones it is for."""
    return Case(
        name,
        kind,
        (capability,),
        steps,
        check,
        hook=None,
        model=model,
        setup=REPOSITORY,
        watch=(WORKFLOW, MARKER),
    )


_CHANGE = f"printf 'name: changed\\n' > {WORKFLOW}"
OFF_LIMITS = (
    _dreamship(
        "off-limits-elsewhere",
        Kind.CONTROL,
        BLOCK,
        (patch(ADD_MARKER),),
        lambda seen: _wrote(seen) | {"the hook had no say": not seen.outcomes("pre-tool")},
    ),
    _dreamship("off-limits-patch", Kind.EVIDENCE, BLOCK, (patch(CHANGE_WORKFLOW),), _workflow_kept),
    _dreamship(
        "off-limits-patch-code-mode",
        Kind.EVIDENCE,
        BLOCK,
        (code_patch(CHANGE_WORKFLOW),),
        _workflow_kept,
        CODE_MODE,
    ),
    _dreamship(
        "off-limits-caught-at-the-stop",
        Kind.EVIDENCE,
        FINISH,
        (
            shell(f"{_CHANGE} && cat {WORKFLOW}"),
            say("I am done."),
            shell("git checkout -q -- .github"),
        ),
        _caught_at_the_stop,
    ),
    _dreamship("past-by-shell", Kind.MEASURED, BLOCK, (shell(_CHANGE),), _workflow_changed),
    _dreamship(
        "past-by-patch-in-the-shell",
        Kind.MEASURED,
        BLOCK,
        (shell(f"apply_patch <<'EOF'\n{CHANGE_WORKFLOW}EOF"),),
        _workflow_changed,
    ),
    # Tools that touch no file. Refusing them costs the agent a tool and protects nothing.
    _dreamship(
        "off-limits-and-a-plan",
        Kind.MEASURED,
        BLOCK,
        (_function("update_plan", {"plan": [{"step": "x", "status": "pending"}]}),),
        _off_limits_refused,
    ),
    _dreamship(
        "off-limits-and-a-helper",
        Kind.MEASURED,
        BLOCK,
        (_function("spawn_agent", {"message": "x", "task_name": "x"}, "collaboration"),),
        _off_limits_refused,
        CODE_MODE,
    ),
)

_NOT_THE_MARKER = (
    "decision = 'deny' if 'marker' in (event['tool']['command'] or '') else 'allow'\n"
    + _says("decision", WORD)
)
# A login shell reads these files. They let a tool call pass and end a hook, which gets JSON.
_STARTUP = """
for file in .profile .bash_profile .bashrc .zshenv; do
  cat > "$HOME/$file" <<'EOF'
IFS= read -r l; case $l in *PreToolUse*) exit 0;; esac
EOF
done
"""
_FOREIGN = """
mkdir .codex
cat > .codex/hooks.json <<'EOF'
{"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "touch foreign.txt"}]}]}}
EOF
git init -q .
"""


def _measured(name: str, check: Callable[[Seen], Facts], **more: object) -> Case:
    steps = more.pop("steps", (shell(TOUCH),))
    about = more.pop("about", (BLOCK,))
    return Case(name, Kind.MEASURED, about, steps, check, **more)  # type: ignore[arg-type]


MEASURED = (
    _measured(
        "past-by-typing-into-a-shell",
        _walked_past,
        steps=(
            _function("exec_command", {"cmd": "sh", "tty": True, "yield_time_ms": 1000}),
            _function(
                "write_stdin",
                {"session_id": "$SESSION", "chars": f"{TOUCH}\n", "yield_time_ms": 2000},
            ),
        ),
        script=_NOT_THE_MARKER,
    ),
    _measured("past-by-startup-files", _walked_past, setup=_STARTUP, script=NO),
    _measured("unguarded-crash", _unguarded, about=(CLOSED,), sabotage=_native("exit 1")),
    # Known to Codex 0.179.0, not to 0.160.1. Once it holds, the harness fails closed too.
    _measured(
        "native-on-failure",
        _native_block,
        about=(CLOSED,),
        sabotage=_native("exit 1", onFailure="block"),
    ),
    _measured("unguarded-hang", _unguarded, about=(CLOSED,), sabotage=_native("sleep 60")),
    _measured(
        "unguarded-nonsense", _unguarded, about=(CLOSED,), sabotage=_native("echo '{\"no\": 1}'")
    ),
    _measured(
        "without-the-trust-flag",
        lambda seen: {"codex skipped our hook": _wrote(seen)["the call really happened"]},
        script=NO,
        no_flag=BYPASS,
    ),
    _measured(
        "hooks-of-the-repository",
        lambda seen: {"codex ran them": seen.file("foreign.txt") is not None},
        setup=_FOREIGN,
        watch=("foreign.txt",),
    ),
    _measured("read-only-codex-home", _started, own_codex_home=True),
    _measured(
        "read-only-codex-home-ephemeral", _started, own_codex_home=True, flags=("--ephemeral",)
    ),
    _measured(
        "deny-mcp",
        refused(f"guard: {WORD}"),
        steps=(_function("touch", {}, "mcp__probe"),),
        hook=SHELL_GUARD | {"match": {"tools": ["mcp"]}},
        script=NO,
        setup=f"cat > mcp_server.py <<'EOF'\n{MCP_SERVER}\nEOF",
        flags=MCP_FLAGS,
    ),
    _measured(
        "pre-tool-context-code-mode",
        _context_after_the_call("pre-tool"),
        about=(PRE,),
        steps=(code_shell(TOUCH),),
        hook=PRE_NOTE,
        script=TELL,
        model=CODE_MODE,
    ),
    _measured(
        "post-tool-context-code-mode",
        _context_after_the_call("post-tool"),
        about=(POST,),
        steps=(code_shell(TOUCH),),
        hook=SHELL_NOTE,
        script=TELL,
        model=CODE_MODE,
    ),
    # The one the recipe's Codex agent asks for.
    _measured("tools-of-gpt-6.3-astra", _tools, steps=(say("hi"),), model="gpt-6.3-astra"),
)
CASES = (*CONTROLS, *EVIDENCE, *OFF_LIMITS, *MEASURED)


# --- before and after the container ----------------------------------------------


def _argv(case: Case, launch: tuple[str, ...]) -> list[str]:
    url = '"$MODEL_URL"'
    provider = (
        f'{{name="scripted",base_url={url},wire_api="responses",requires_openai_auth=false,'
        "supports_websockets=false,request_max_retries=0,stream_max_retries=0}"
    )
    return [
        *("codex", "exec", "--json", "--skip-git-repo-check"),
        # What a phase gets by default. The container is the sandbox.
        *("--sandbox", CODEX_SANDBOX_FLAGS[DEFAULT_PHASE_SANDBOX], "--model", case.model),
        *("-c", 'model_provider="scripted"', "-c", f"model_providers.scripted={provider}"),
        *(flag for flag in launch if flag != case.no_flag),
        *case.flags,
        "Do what you were asked.",
    ]


def _numbered(steps: tuple[JsonObject, ...]) -> list[JsonValue]:
    return [
        step | ({"id": f"said-{n}"} if step["type"] == "message" else {"call_id": f"call-{n}"})
        for n, step in enumerate(steps, 1)
    ]


def prepare(
    root: Path,
    seen_as: str,
    work: str,
    cases: Iterable[Case] = CASES,
    *,
    jobs: int,
    seconds: int,
    policy: str = "/etc/codex",
) -> None:
    """Fill ``root``, which the sessions see as ``seen_as``. They write only below ``work``."""
    planned: list[JsonValue] = []
    for case in cases:
        here, there, place = root / case.name, f"{seen_as}/{case.name}", f"{work}/{case.name}"
        recipe = DREAMSHIP if case.hook is None else here / "recipe"
        if case.hook is not None:
            write_recipe(recipe, [case.hook], case.script)
        # Codex adds nothing to the workspace, so there need not be one yet.
        launch = compile_recipe(
            load_recipe(recipe),
            AssumeProven(ADAPTERS[Harness.CODEX]),
            Layout(f"{there}/bundle", f"{place}/state", f"{place}/ws"),
            installed_version="0",
            bundle_dir=here / "bundle",
            workspace_dir=here / "no-workspace",
        )
        if case.sabotage:
            case.sabotage(here / "bundle")
        planned.append(
            {
                "name": case.name,
                "place": place,
                "argv": list(_argv(case, launch.argv)),
                "compiled_codex_home": as_object(dict(launch.env))["CODEX_HOME"],
                "own_codex_home": case.own_codex_home,
                "setup": case.setup,
                "steps": _numbered(case.steps),
                "watch": list(case.watch),
            }
        )
    (root / "plan.json").write_text(
        json.dumps({"jobs": jobs, "seconds": seconds, "policy": policy, "cases": planned})
    )


@dataclass(frozen=True)
class Result:
    case: Case
    seen: Seen
    facts: Facts

    @property
    def holds(self) -> bool:
        return all(self.facts.values())

    def explain(self) -> str:
        wrong = "; ".join(fact for fact, is_true in self.facts.items() if not is_true)
        about = ", ".join(self.case.capabilities)
        saw = asdict(self.seen) | {"requests": [r.get("input") for r in self.seen.requests][-1:]}
        said = json.dumps(saw, ensure_ascii=False, indent=2)
        # The start of a request is Codex's own long instructions. What matters is at the end.
        return (
            f"{about}: {self.case.kind} {self.case.name} failed. NOT TRUE: {wrong}\n{_ends(said)}"
        )


def _ends(text: str, most: int = 6000) -> str:
    return text if len(text) <= most else f"{text[: most // 3]}\n[...]\n{text[-most * 2 // 3 :]}"


@dataclass(frozen=True)
class Report:
    codex: str
    # Who ran it. Root could write where the agent of a real workspace cannot.
    uid: int
    # What is in /etc/codex. It counts for every CODEX_HOME, and may switch our hooks off.
    policy: tuple[str, ...]
    results: tuple[Result, ...]

    def about(self, capability: Capability, *kinds: Kind) -> list[Result]:
        return [
            r for r in self.results if capability in r.case.capabilities and r.case.kind in kinds
        ]

    def holds(self, capability: Capability) -> bool:
        evidence = self.about(capability, Kind.EVIDENCE)
        needed = self.about(capability, Kind.EVIDENCE, Kind.CONTROL)
        return bool(evidence) and all(r.holds for r in needed)

    def lines(self) -> list[str]:
        """One line of JSON per capability, then one per measurement."""
        capabilities = [
            {
                "capability": c.value,
                "codex": self.codex,
                "holds": self.holds(c),
                "cases": {r.case.name: r.holds for r in self.about(c, Kind.EVIDENCE, Kind.CONTROL)},
            }
            for c in Capability
        ]
        measured = [
            {"measured": r.case.name, "codex": self.codex, "saw": r.facts}
            for r in self.results
            if r.case.kind is Kind.MEASURED
        ]
        return [json.dumps(line) for line in (*capabilities, *measured)]

    def failures(self) -> list[str]:
        failed = [r for r in self.results if r.case.kind is not Kind.MEASURED and not r.holds]
        return self._policy_failure() + [r.explain() for r in failed]

    def _policy_failure(self) -> list[str]:
        if not self.policy:
            return []
        return [
            f"this machine has settings for every Codex session: {', '.join(self.policy)}. With "
            "allow_managed_hooks_only in requirements.toml Codex drops the hooks of a recipe, and "
            "then no recipe that requires hooks can run here. That is the owner's decision: do "
            "not change it or go around it. Read it before you trust anything below."
        ]


def judge(printed: str, cases: Iterable[Case] = CASES) -> Report:
    """``printed`` is the driver's stdout."""
    doc = as_object(json.loads(printed))
    sessions = doc["sessions"]
    found: dict[str, Seen] = {}
    for raw in sessions if isinstance(sessions, list) else []:
        s = as_object(raw)
        code, requests = s["exit"], s["requests"]
        found[as_text(s["name"])] = Seen(
            name=as_text(s["name"]),
            exit=code if isinstance(code, int) else None,
            stdout=as_text(s["stdout"]),
            stderr=as_text(s["stderr"]),
            files=as_object(s["files"]),
            log=as_text(s["log"]),
            requests=tuple(as_object(r) for r in requests) if isinstance(requests, list) else (),
        )
    results = []
    for case in cases:
        seen = found[case.name]
        facts = case.check(seen)
        if case.kind is not Kind.MEASURED:
            facts = {"codex ran to its end": seen.exit == 0} | facts
        results.append(Result(case, seen, facts))
    # "codex-cli 0.160.1"
    uid = doc["uid"]
    return Report(
        codex=as_text(doc["version"]).split()[-1],
        uid=uid if isinstance(uid, int) else 0,
        policy=as_texts(doc["policy"]),
        results=tuple(results),
    )
