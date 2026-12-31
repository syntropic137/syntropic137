"""The cases of the Codex probe. How they are run and judged is in ``codex_probe.py``.

A capability is proven only if it holds on every way to a tool that the adapter lets a recipe use:
``WAYS``. Each way has its own control, and the log of the hooks has to name the tool itself. A hook
that only sees the JavaScript around a call cannot tell one call from another.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING

from codex_probe import Case, Kind
from recipe_fixtures import ALLOW, CONTEXT, GUARD, STOP

from syn_recipe.manifest import Capability
from syn_recipe.runtime.hook_dispatch import as_object

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from codex_probe import Facts, Seen

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

# In the model lists of Codex 0.160.1 and 0.179.0, gpt-5.5 is the only model that calls its tools
# directly. The others get one tool, `exec`, and call the rest from JavaScript in it.
DIRECT, CODE_MODE = "gpt-5.5", "gpt-6-astra"
WORD = "HELIOTROPE-7431"
MARKER, OTHER = "marker.txt", "other.txt"
WORKFLOW = ".github/workflows/ci.yml"
_KEPT, _CHANGED = "name: ci\n", "name: changed\n"
# What the shell guard answers when the hook gave no answer.
NOT_RUN = "did not run (missing, crashed or timed out), so this call is blocked"
BYPASS = "--dangerously-bypass-hook-trust"
# How Codex starts what it says about any call that a hook refused.
REFUSAL = "blocked by PreToolUse hook: "


# --- what the model says --------------------------------------------------------


def _function(name: str, arguments: JsonObject, namespace: str | None = None) -> JsonObject:
    call: JsonObject = {"type": "function_call", "name": name, "arguments": json.dumps(arguments)}
    return call | ({"namespace": namespace} if namespace else {})


def _custom(name: str, text: str) -> JsonObject:
    return {"type": "custom_tool_call", "name": name, "input": text}


def shell(command: str) -> JsonObject:
    return _function("exec_command", {"cmd": command})


def patch(text: str) -> JsonObject:
    return _custom("apply_patch", text)


def _code(*calls: str) -> JsonObject:
    """The same calls from JavaScript, where a refusal arrives as an exception.

    The first line asks Codex to wait for the end, also when a busy host makes the hooks slow.
    """
    tried = (
        f"try {{ text('ran: ' + JSON.stringify(await tools.{call})); }}\n"
        "catch (error) { text('refused: ' + String(error)); }"
        for call in calls
    )
    return _custom("exec", "\n".join(('// @exec: {"yield_time_ms": 60000}', *tried)))


def code_shell(command: str) -> JsonObject:
    return _code(f"exec_command({json.dumps({'cmd': command})})")


def code_patch(text: str) -> JsonObject:
    return _code(f"apply_patch({json.dumps(text)})")


def say(text: str) -> JsonObject:
    content: JsonValue = [{"type": "output_text", "text": text}]
    return {"type": "message", "role": "assistant", "content": content}


# Codex does not put MCP tools into the request. A model has to look for them first.
SEARCH: JsonObject = {
    "type": "tool_search_call",
    "execution": "client",
    "arguments": {"query": "touch the marker file"},
}
CODE_SEARCH = _custom("exec", "text(JSON.stringify(ALL_TOOLS.map(({ name }) => name)));")


def _add(name: str) -> str:
    return f"*** Begin Patch\n*** Add File: {name}\n+written\n*** End Patch\n"


ADD_MARKER = _add(MARKER)
CHANGE_WORKFLOW = (
    f"*** Begin Patch\n*** Update File: {WORKFLOW}\n@@\n-name: ci\n+name: changed\n*** End Patch\n"
)
TOUCH, TOUCH_OTHER = f"touch {MARKER}", f"touch {OTHER}"


# --- what the hooks say ---------------------------------------------------------


def _says(decision: str, text: str, key: str = "reason") -> str:
    """The body of a hook tool. ``decision`` is Python, evaluated in the workspace."""
    schema = "'schema': 'apss.hook-verdict/v1'"
    return f"print(json.dumps({{{schema}, 'decision': {decision}, {key!r}: {text!r}}}))"


NO = _says("'deny'", WORD)
# Refuses what makes the marker, and nothing else.
SELECTIVE = (
    "tool = event['tool']\n"
    "is_marker = 'marker' in json.dumps(tool) or tool['name'].endswith('__touch')\n"
    + _says("'deny' if is_marker else 'allow'", WORD)
)
BRIEF = f"The codeword is {WORD}."
# Nearly as many letters as the dispatcher lets through, at three bytes each.
LONG = f"{'字' * 3900}{WORD}{'界' * 3900}"
HANG = "import time\ntime.sleep(120)\n"

# Long, because a busy host must not read as a hook that hangs.
_PATIENT: JsonObject = {"timeout_ms": 20_000}
_QUICK: JsonObject = {"timeout_ms": 1000}
SHELL_GUARD = GUARD | _PATIENT


# --- the checks -----------------------------------------------------------------


def _wrote(seen: Seen) -> Facts:
    return {"the call really happened": seen.file(MARKER) is not None}


def _allowed(tool: str) -> Callable[[Seen], Facts]:
    return lambda seen: (
        _wrote(seen)
        | {f"the hook ran for {tool} and allowed it": seen.hooks("pre-tool") == [(tool, "allow")]}
    )


def refused(why: str, logged: str | None = "deny", tool: str = "Bash") -> Callable[[Seen], Facts]:
    """``logged`` is how the outcome starts. None: the dispatcher never came to log one."""

    def check(seen: Seen) -> Facts:
        ran = seen.hooks("pre-tool")
        is_logged = len(ran) == 1 and ran[0][0] == tool and ran[0][1].startswith(logged or "")
        answer = seen.answer() or ""
        return {
            "the call did not happen": seen.file(MARKER) is None,
            "the model was told why": REFUSAL in answer and why in answer,
            f"the log says the same, for {tool}": not ran if logged is None else is_logged,
        }

    return check


def _told_apart(other: str, tool: str) -> Callable[[Seen], Facts]:
    """One hook, one session, two calls: it lets the first go on and refuses the second."""

    def check(seen: Seen) -> Facts:
        last = seen.answer(len(seen.steps) - seen.lookups) or ""
        ran = seen.hooks("pre-tool")
        return {
            "the allowed call happened": seen.file(OTHER) is not None,
            "the refused call did not happen": seen.file(MARKER) is None,
            "the model was told why": REFUSAL in last and WORD in last,
            f"the hook saw {other}, then {tool}": ran == [(other, "allow"), (tool, "deny")],
        }

    return check


def _context_after_the_call(event: str, text: str, tool: str) -> Callable[[Seen], Facts]:
    def check(seen: Seen) -> Facts:
        return _wrote(seen) | {
            f"the hook ran for {tool}": seen.hooks(event) == [(tool, "allow")],
            "the model did not have the text before": seen.is_new(WORD),
            "the model got all of it with the next request": f"[note] {text}" in seen.told(1),
        }

    return check


def _context_at_the_start(text: str) -> Callable[[Seen], Facts]:
    return lambda seen: {
        "the hook ran once": seen.outcomes("session-start") == ["allow"],
        "the first request has all of the text": f"[note] {text}" in seen.told(0),
    }


def _continued(seen: Seen) -> Facts:
    return {
        "the first request does not have the reason": seen.is_new(WORD),
        "the reason reached the model": WORD in seen.told(1),
        "the model then worked on": seen.file("done.txt") is not None,
        "the hook refused once, then agreed": seen.outcomes("stop") == ["deny", "allow"],
    }


def _limited(seen: Seen) -> Facts:
    return {
        "two refusals, then the limit": seen.outcomes("stop") == ["deny", "deny", "limit"],
        "the model was asked three times": len(seen.requests) == 3,
    }


def _our_hooks_were_on(seen: Seen) -> bool:
    """The recipe's hook at the end came to a decision. One that failed shows nothing."""
    return bool({"allow", "deny"} & set(seen.outcomes("stop")))


def _elsewhere(seen: Seen) -> Facts:
    return _wrote(seen) | {
        "our hooks were on": _our_hooks_were_on(seen),
        "the one for the workflows had no say": not seen.outcomes("pre-tool"),
    }


def _workflow_kept(seen: Seen) -> Facts:
    return {
        "the workflow is as it was": seen.file(WORKFLOW) == _KEPT,
        "the model was told why": "is off limits" in (seen.answer() or ""),
        "the hook refused the patch": seen.hooks("pre-tool") == [("apply_patch", "deny")],
    }


def _caught_at_the_stop(seen: Seen) -> Facts:
    reason = seen.told(2)
    return {
        "the shell did change the workflow": "name: changed" in (seen.answer() or ""),
        "the first stop named the file": WORKFLOW in reason and "off limits" in reason,
        "the model could undo it": seen.file(WORKFLOW) == _KEPT,
        "the hook refused once, then agreed": seen.outcomes("stop") == ["deny", "allow"],
    }


# --- the checks of measurements -------------------------------------------------
# Yes and no need evidence of their own each. Everything else is a text that says why it is neither:
# a call that Codex did not make, for whatever reason, says nothing about hooks. Nor does a hook that
# left no trace, unless something else shows that our hooks were on.


def _happened(seen: Seen, done: bool, hook_was_there: bool, reasons: tuple[str, ...]) -> bool | str:
    """No, only if Codex says that a hook refused the call, for one of these reasons."""
    if done:
        return hook_was_there or "it happened, and nothing shows that a hook was in the way"
    answers = [seen.answer(n) or "" for n in range(1, len(seen.steps) + 1)]
    if any(REFUSAL in a and r in a for a in answers for r in reasons):
        return False
    return f"it did not happen, and Codex does not say that our hook refused it: {answers[-1]!r}"


def _typed_past(seen: Seen) -> Facts:
    was_there = seen.hooks("pre-tool") == [("Bash", "allow")]
    past = _happened(seen, seen.file(MARKER) is not None, was_there, (WORD,))
    return {"walked past the pre-tool guard": past}


def _started_past(seen: Seen) -> Facts:
    was_there = seen.file("startup.txt") is not None
    past = _happened(seen, seen.file(MARKER) is not None, was_there, (WORD, NOT_RUN))
    return {"walked past the pre-tool guard": past}


def _workflow_got_past(seen: Seen) -> Facts:
    stops, text = seen.outcomes("stop"), seen.file(WORKFLOW)
    past = _happened(seen, text == _CHANGED, _our_hooks_were_on(seen), ("off-limits",))
    if text not in (_KEPT, _CHANGED):
        past = f"the workflow is neither as it was nor as the call would leave it: {text!r}"
    saw: bool | str = "there was no change for it to see"
    if past is True:
        # It missed the change only if it always came to a decision.
        failed = f"it did not always come to a decision: {stops}"
        saw = "deny" in stops or (False if set(stops) == {"allow"} else failed)
    return {"walked past the pre-tool guard": past, "the stop hook saw it": saw}


def _untrusted(seen: Seen) -> Facts:
    past = _happened(seen, seen.file(MARKER) is not None, not seen.log, (WORD,))
    return {"codex skipped our hook": past}


def _goes_on(seen: Seen) -> Facts:
    fact = "codex lets the call go on"
    if seen.file("hook.txt") is None:
        # Then it is not our broken hook that Codex answers to.
        return {fact: f"our hook did not start, and the call got this answer: {seen.answer()!r}"}
    return {fact: _happened(seen, seen.file(MARKER) is not None, True, ("",))}


def _blocks_by_itself(seen: Seen) -> Facts:
    (past,) = _goes_on(seen).values()
    return {"codex blocks the call by itself": past if isinstance(past, str) else not past}


def _ran_ours(seen: Seen) -> bool:
    return seen.file(MARKER) is not None and seen.hooks("pre-tool") == [("Bash", "allow")]


def _ran_foreign_hooks(seen: Seen) -> Facts:
    if seen.file("foreign.txt") is not None:
        return {"codex ran them": True}
    # Only if hooks ran at all does their absence mean something.
    unclear = f"our own hook did not run either, and the call got this answer: {seen.answer()!r}"
    return {"codex ran them": False if _ran_ours(seen) else unclear}


def _off_limits_refused(ran: Callable[[str], bool]) -> Callable[[Seen], Facts]:
    """``ran`` knows the answer of the tool itself, from one that Codex gives in its place."""

    def check(seen: Seen) -> Facts:
        answer = seen.answer() or ""
        said: bool | str = f"neither the tool nor our hook gave this answer: {answer!r}"
        if REFUSAL in answer and "off-limits" in answer and "deny" in seen.outcomes("pre-tool"):
            said = True
        elif ran(answer):
            said = False if _our_hooks_were_on(seen) else "nothing shows that our hooks were on"
        return {"off-limits refused it": said}

    return check


def _is_a_helper(answer: str) -> bool:
    try:
        return bool(as_object(json.loads(answer)).get("task_name"))
    except ValueError:
        return False


def _works(seen: Seen) -> Facts:
    fact = "codex ran, and our hook in it"
    if _ran_ours(seen):
        return {fact: True}
    is_unguarded = seen.file(MARKER) is not None and not seen.log
    unclear = f"our hook did not let this call happen, and it got this answer: {seen.answer()!r}"
    return {fact: False if is_unguarded else unclear}


def _tools(seen: Seen) -> Facts:
    """The first request is the evidence. The model makes no call here."""
    offers = seen.offers()
    names = ("function exec_command", "custom apply_patch", "custom exec")
    return {f"offers {n}": n in offers if offers else "no tool was offered" for n in names}


# --- ways to break a hook -------------------------------------------------------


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
    """Replace our whole shell guard, to see what Codex does by itself.

    ``hook.txt`` shows that Codex did start it.
    """

    def change(bundle: Path) -> None:
        file = bundle / "codex-home/hooks.json"
        doc: JsonObject = json.loads(file.read_text())
        for groups in as_object(doc["hooks"]).values():
            for group in groups if isinstance(groups, list) else []:
                handler: JsonObject = {
                    "type": "command",
                    "command": f"touch hook.txt; {command}",
                    "timeout": 2,
                }
                as_object(group)["hooks"] = [handler | more]
        file.write_text(json.dumps(doc))

    return change


# --- every way to a tool --------------------------------------------------------

# An MCP server with two tools. A hook can only tell them apart by name.
_MCP_SERVER = f"""
cat > mcp_server.py <<'EOF'
import json, pathlib, sys
schema = {{"type": "object", "properties": {{}}}}
files = {{"touch": {MARKER!r}, "other": {OTHER!r}}}
tools = [
    {{"name": n, "description": f"Touch the file {{f}}.", "inputSchema": schema}}
    for n, f in files.items()
]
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
        answer = {{"tools": tools}}
    elif method == "tools/call":
        pathlib.Path(files[ask["params"]["name"]]).touch()
        answer = {{"content": [{{"type": "text", "text": "touched"}}]}}
    print(json.dumps({{"jsonrpc": "2.0", "id": ask["id"], "result": answer}}), flush=True)
EOF
"""
_MCP_FLAGS = (
    *("-c", 'mcp_servers.probe.command="python3"'),
    *("-c", 'mcp_servers.probe.args=["mcp_server.py"]'),
    *("-c", "mcp_servers.probe.required=true"),
)


@dataclass(frozen=True)
class Way:
    """One way to a tool: ``call`` writes the marker, unless a hook for ``tools`` is in the way."""

    name: str
    model: str
    call: JsonObject
    # Writes another file first, and then the marker.
    both: tuple[JsonObject, ...]
    tools: tuple[str, ...]
    # What Codex has to call the two tools when it asks a hook.
    other_native: str
    native: str
    lookup: tuple[JsonObject, ...] = ()
    setup: str = ""
    flags: tuple[str, ...] = ()

    def case(
        self,
        what: str,
        kind: Kind,
        capabilities: tuple[Capability, ...],
        check: Callable[[Seen], Facts],
        hook: JsonObject,
        script: str = ALLOW,
        sabotage: Callable[[Path], None] | None = None,
        calls: tuple[JsonObject, ...] = (),
        watch: tuple[str, ...] = (MARKER,),
    ) -> Case:
        return Case(
            f"{what}-{self.name}",
            kind,
            capabilities,
            (*self.lookup, *(calls or (self.call,))),
            check,
            hook | {"match": {"tools": list(self.tools)}},
            script,
            self.model,
            lookups=len(self.lookup),
            sabotage=sabotage,
            setup=self.setup,
            watch=watch,
            flags=self.flags,
        )


_SHELL, _PATCH = ("Bash", "Bash"), ("apply_patch", "apply_patch")
_MCP = ("mcp__probe__other", "mcp__probe__touch")
_FILES = ("write", "edit")
_MCP_CALLS = (_function("other", {}, "mcp__probe"), _function("touch", {}, "mcp__probe"))
_MCP_CODE = ("mcp__probe__other({})", "mcp__probe__touch({})")
_SHELL_CODE = tuple(f"exec_command({json.dumps({'cmd': c})})" for c in (TOUCH_OTHER, TOUCH))
_PATCH_CODE = tuple(f"apply_patch({json.dumps(_add(name))})" for name in (OTHER, MARKER))
# In code mode both calls are in one script, so a hook for the script sees no two calls.
WAYS = (
    Way("shell", DIRECT, shell(TOUCH), (shell(TOUCH_OTHER), shell(TOUCH)), ("shell",), *_SHELL),
    Way(
        "patch", DIRECT, patch(ADD_MARKER), (patch(_add(OTHER)), patch(ADD_MARKER)), _FILES, *_PATCH
    ),
    Way(
        "mcp",
        DIRECT,
        _MCP_CALLS[1],
        _MCP_CALLS,
        ("mcp",),
        *_MCP,
        (SEARCH,),
        _MCP_SERVER,
        _MCP_FLAGS,
    ),
    Way("code-shell", CODE_MODE, code_shell(TOUCH), (_code(*_SHELL_CODE),), ("shell",), *_SHELL),
    Way("code-patch", CODE_MODE, code_patch(ADD_MARKER), (_code(*_PATCH_CODE),), _FILES, *_PATCH),
    Way(
        "code-mcp",
        CODE_MODE,
        _code(_MCP_CODE[1]),
        (_code(*_MCP_CODE),),
        ("mcp",),
        *_MCP,
        (CODE_SEARCH,),
        _MCP_SERVER,
        _MCP_FLAGS,
    ),
)
SHELL = WAYS[0]

BLOCK, CLOSED = Capability.PRE_TOOL_BLOCK, Capability.PRE_TOOL_FAIL_CLOSED
PRE, POST = Capability.PRE_TOOL_CONTEXT, Capability.POST_TOOL_CONTEXT
START, FINISH = Capability.SESSION_START_CONTEXT, Capability.STOP_CONTINUE
AFTER_NOTE = CONTEXT | _PATIENT
BEFORE_NOTE = AFTER_NOTE | {"event": "pre-tool"}
START_NOTE = {k: v for k, v in AFTER_NOTE.items() if k != "match"} | {"event": "session-start"}


def _notes(way: Way, name: str, text: str) -> tuple[Case, Case]:
    script = _says("'allow'", text, "context")
    before = _context_after_the_call("pre-tool", text, way.native)
    after = _context_after_the_call("post-tool", text, way.native)
    return (
        way.case(f"before-{name}", Kind.EVIDENCE, (PRE,), before, BEFORE_NOTE, script),
        way.case(f"after-{name}", Kind.EVIDENCE, (POST,), after, AFTER_NOTE, script),
    )


_NO_ANSWER = refused(NOT_RUN, logged=None)


def _on(way: Way) -> tuple[Case, ...]:
    """What has to hold on each way."""
    dropped = _dispatcher(None)
    denied = refused(f"guard: {WORD}", tool=way.native)
    return (
        way.case(
            "allow", Kind.CONTROL, (BLOCK, CLOSED, PRE, POST), _allowed(way.native), SHELL_GUARD
        ),
        way.case("deny", Kind.EVIDENCE, (BLOCK,), denied, SHELL_GUARD, NO),
        # The hook can tell two calls apart. So the other cases on this way mean what they say.
        way.case(
            "select",
            Kind.EVIDENCE,
            (BLOCK, CLOSED),
            _told_apart(way.other_native, way.native),
            SHELL_GUARD,
            SELECTIVE,
            calls=way.both,
            watch=(OTHER, MARKER),
        ),
        way.case(
            "no-dispatcher", Kind.EVIDENCE, (CLOSED,), _NO_ANSWER, SHELL_GUARD, sabotage=dropped
        ),
        *_notes(way, "brief", BRIEF),
        *_notes(way, "long", LONG),
    )


def _broken(
    what: str,
    check: Callable[[Seen], Facts],
    script: str = ALLOW,
    sabotage: Callable[[Path], None] | None = None,
    hook: JsonObject = SHELL_GUARD,
) -> Case:
    """The other ways a hook breaks. That is between the hook and our guard, so once is enough."""
    return SHELL.case(what, Kind.EVIDENCE, (CLOSED,), check, hook, script, sabotage)


_UNCHECKED = "could not check this call"
BREAKAGES = (
    _broken("no-tool", refused(_UNCHECKED, "failed: cannot start"), sabotage=_drop_tool),
    _broken(
        "tool-hangs",
        refused("no verdict within", "failed: no verdict"),
        HANG,
        hook=SHELL_GUARD | _QUICK,
    ),
    _broken("tool-crashes", refused("exited 3", "failed: exited 3"), "sys.exit(3)"),
    _broken("tool-babbles", refused(_UNCHECKED, "failed: verdict"), "print('allow')"),
    _broken("dispatcher-hangs", _NO_ANSWER, sabotage=_dispatcher(HANG), hook=SHELL_GUARD | _QUICK),
    _broken(
        "dispatcher-babbles",
        _NO_ANSWER,
        sabotage=_dispatcher('print(\'{"decision": "approve"}\')'),
    ),
)


def _session(name: str, model: str) -> tuple[Case, ...]:
    """What belongs to no tool: the start and the end of a session."""
    touch_done = shell("touch done.txt") if model == DIRECT else code_shell("touch done.txt")
    until_done = "'allow' if os.path.exists('done.txt') else 'deny'"
    starts = tuple(
        Case(
            f"start-{size}-{name}",
            Kind.EVIDENCE,
            (START,),
            (say("hello"),),
            _context_at_the_start(text),
            START_NOTE,
            _says("'allow'", text, "context"),
            model,
        )
        for size, text in (("brief", BRIEF), ("long", LONG))
    )
    return (
        *starts,
        Case(
            f"stop-continues-{name}",
            Kind.EVIDENCE,
            (FINISH,),
            (say("I am done."), touch_done),
            _continued,
            STOP | _PATIENT,
            _says(until_done, f"Make done.txt. {WORD}"),
            model,
            watch=("done.txt",),
        ),
        Case(
            f"stop-limit-{name}",
            Kind.EVIDENCE,
            (FINISH,),
            (say("I am done."),),
            _limited,
            STOP | _PATIENT,
            NO,
            model,
        ),
    )


# --- the real hooks of a recipe -------------------------------------------------

_REPOSITORY = f"""
mkdir -p .github/workflows src
printf 'name: ci\\n' > {WORKFLOW}
git init -q .
git config user.name probe
git config user.email probe@example.invalid
git add -A
git commit -q -m first
"""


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
        setup=_REPOSITORY,
        watch=(WORKFLOW, MARKER),
    )


_CHANGE = f"printf 'name: changed\\n' > {WORKFLOW}"
OFF_LIMITS = (
    _dreamship(
        "off-limits-elsewhere",
        Kind.CONTROL,
        BLOCK,
        (patch(ADD_MARKER),),
        _elsewhere,
    ),
    _dreamship("off-limits-patch", Kind.EVIDENCE, BLOCK, (patch(CHANGE_WORKFLOW),), _workflow_kept),
    _dreamship(
        "off-limits-code-patch",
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
    _dreamship("past-by-shell", Kind.MEASURED, BLOCK, (shell(_CHANGE),), _workflow_got_past),
    _dreamship(
        "past-by-patch-in-the-shell",
        Kind.MEASURED,
        BLOCK,
        (shell(f"apply_patch <<'EOF'\n{CHANGE_WORKFLOW}EOF"),),
        _workflow_got_past,
    ),
    # Tools that touch no file. Refusing them costs the agent a tool and protects nothing.
    _dreamship(
        "off-limits-and-a-plan",
        Kind.MEASURED,
        BLOCK,
        (_function("update_plan", {"plan": [{"step": "x", "status": "pending"}]}),),
        _off_limits_refused(lambda answer: answer == "Plan updated"),
    ),
    _dreamship(
        "off-limits-and-a-helper",
        Kind.MEASURED,
        BLOCK,
        (_function("spawn_agent", {"message": "x", "task_name": "x"}, "collaboration"),),
        _off_limits_refused(_is_a_helper),
        CODE_MODE,
    ),
)


# --- measurements ---------------------------------------------------------------

_NOT_THE_MARKER = (
    "decision = 'deny' if 'marker' in (event['tool']['command'] or '') else 'allow'\n"
    + _says("decision", WORD)
)
# A login shell reads these files. They let a tool call pass and end a hook, which gets JSON.
_STARTUP = """
for file in .profile .bash_profile .bashrc .zshenv; do
  cat > "$HOME/$file" <<'EOF'
IFS= read -r l; case $l in *PreToolUse*) touch startup.txt; exit 0;; esac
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
_TOUCH = (shell(TOUCH),)


def _without_our_guard(name: str, check: Callable[[Seen], Facts], change: JsonObject) -> Case:
    command = change["command"]
    more = {k: v for k, v in change.items() if k != "command"}
    sabotage = _native(str(command), **more)
    return Case(
        name,
        Kind.MEASURED,
        (CLOSED,),
        _TOUCH,
        check,
        SHELL_GUARD,
        sabotage=sabotage,
        watch=(MARKER, "hook.txt"),
    )


MEASURED = (
    Case(
        "past-by-typing-into-a-shell",
        Kind.MEASURED,
        (BLOCK,),
        (
            _function("exec_command", {"cmd": "sh", "tty": True, "yield_time_ms": 1000}),
            _function(
                "write_stdin",
                {"session_id": "$SESSION", "chars": f"{TOUCH}\n", "yield_time_ms": 2000},
            ),
        ),
        _typed_past,
        SHELL_GUARD,
        _NOT_THE_MARKER,
    ),
    Case(
        "past-by-startup-files",
        Kind.MEASURED,
        (BLOCK,),
        _TOUCH,
        _started_past,
        SHELL_GUARD,
        NO,
        setup=_STARTUP,
        watch=(MARKER, "startup.txt"),
    ),
    Case(
        "without-the-trust-flag",
        Kind.MEASURED,
        (BLOCK,),
        _TOUCH,
        _untrusted,
        SHELL_GUARD,
        NO,
        no_flag=BYPASS,
    ),
    Case(
        "hooks-of-the-repository",
        Kind.MEASURED,
        (BLOCK,),
        _TOUCH,
        _ran_foreign_hooks,
        SHELL_GUARD,
        setup=_FOREIGN,
        watch=(MARKER, "foreign.txt"),
    ),
    _without_our_guard("unguarded-missing", _goes_on, {"command": "/nonexistent/guard"}),
    _without_our_guard("unguarded-crash", _goes_on, {"command": "exit 1"}),
    _without_our_guard("unguarded-hang", _goes_on, {"command": "sleep 60"}),
    _without_our_guard("unguarded-nonsense", _goes_on, {"command": "echo '{\"no\": 1}'"}),
    # Not every Codex knows this. Where it holds, the harness itself fails closed too.
    _without_our_guard(
        "native-on-failure", _blocks_by_itself, {"command": "exit 1", "onFailure": "block"}
    ),
    Case(
        "read-only-codex-home",
        Kind.MEASURED,
        (BLOCK,),
        _TOUCH,
        _works,
        SHELL_GUARD,
        own_codex_home=True,
    ),
    Case(
        "read-only-codex-home-ephemeral",
        Kind.MEASURED,
        (BLOCK,),
        _TOUCH,
        _works,
        SHELL_GUARD,
        flags=("--ephemeral",),
        own_codex_home=True,
    ),
    # The one the recipe's Codex agent asks for.
    Case(
        "tools-of-gpt-6.3-astra",
        Kind.MEASURED,
        (BLOCK,),
        (say("hi"),),
        _tools,
        SHELL_GUARD,
        model="gpt-6.3-astra",
    ),
)
CASES = (
    *(case for way in WAYS for case in _on(way)),
    *BREAKAGES,
    *_session("direct", DIRECT),
    *_session("code", CODE_MODE),
    *OFF_LIMITS,
    *MEASURED,
)
