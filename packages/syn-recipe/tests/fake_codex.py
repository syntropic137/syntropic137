#!/usr/bin/env python3
"""A stand-in for Codex, to test the probe where the real one may not run.

It proves nothing about Codex. It does what Codex 0.160.1's source says about hooks, just enough of
it for the probe's cases, so a test can see that the probe accepts a Codex that behaves and names
what is wrong with one that does not. ``FAKE_CODEX_DEFECT`` picks what is wrong.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

DEFECT = os.environ.get("FAKE_CODEX_DEFECT", "")
# "leaves a link at marker.txt": what is in the place of that file in the end.
LEAVES = re.fullmatch(r"leaves (a link|a directory|no access) at (.+)", DEFECT)
# "logs X at the stop": in place of the outcome of that hook.
LOGS = re.fullmatch(r"logs (.+) at the stop", DEFECT)
# Codex takes an answer with any other key for a failed hook, and then the call goes on.
KNOWN_KEYS = {"decision", "reason", "hookSpecificOutput"}
KNOWN_SPECIFIC = {
    "hookEventName",
    "permissionDecision",
    "permissionDecisionReason",
    "additionalContext",
}
PREVIEW_ABOVE_TOKENS = 2500
MATCHER_ALIASES = {"apply_patch": {"apply_patch", "Write", "Edit"}}
MCP_NAMES = ["mcp__probe__touch", "mcp__probe__other"]


def _tool(name, kind="function", description="x"):
    return {"type": kind, "name": name, "description": description}


def _namespace(name, *tools):
    return {"type": "namespace", "name": name, "description": "x", "tools": list(tools)}


MCP_TOOLS = _namespace("mcp__probe", _tool("touch"), _tool("other"))
NESTED = """Runs JavaScript.
### `exec_command`
declare const tools: { exec_command(args: { cmd: string; }): Promise<string>; };
### `apply_patch`
declare const tools: { apply_patch(input: string): Promise<string>; };
"""


class RefusedError(Exception):
    pass


class Codex:
    def __init__(self, argv):
        self.url = re.search(r'base_url="([^"]+)"', " ".join(argv))[1]
        self.is_code_mode = argv[argv.index("--model") + 1].startswith("gpt-6")
        self.has_mcp = any(part.startswith("mcp_servers.") for part in argv)
        self.input = [{"type": "message", "role": "user", "content": argv[-1]}]
        file = Path(os.environ["CODEX_HOME"]) / "hooks.json"
        is_trusted = "--dangerously-bypass-hook-trust" in argv and DEFECT != "no hooks"
        # Set while JavaScript runs, if its hooks are for the script and not for what it calls.
        self.is_inside = False
        self.hooks = json.loads(file.read_text())["hooks"] if is_trusted else {}

    # --- hooks

    def _hook(self, handler, payload):
        """A hook that fails in any way has no objection."""
        if LOGS and payload["hook_event_name"] == "Stop":
            Path("../state").mkdir(exist_ok=True)
            with Path("../state/hooks.jsonl").open("a") as log:
                log.write(json.dumps({"event": "stop", "outcome": LOGS[1]}) + "\n")
            return {}
        try:
            ran = subprocess.run(
                ["/bin/sh", "-c", handler["command"]],
                input=json.dumps(payload),
                capture_output=True,
                text=True,
                timeout=handler["timeout"],
                check=False,
            )
            said = json.loads(ran.stdout or "{}") if ran.returncode == 0 else {}
        except (subprocess.TimeoutExpired, ValueError):
            said = {}
        if not isinstance(said, dict) or set(said) - KNOWN_KEYS:
            return {}
        specific = said.get("hookSpecificOutput", {})
        if set(specific) - KNOWN_SPECIFIC:
            return {}
        limit = handler.get("additionalContextLimit", PREVIEW_ABOVE_TOKENS)
        text = specific.get("additionalContext", "")
        if DEFECT == "always previews" or 0 < limit < len(text.encode()) / 4:
            specific["additionalContext"] = text[:100] + text[-100:]
        if DEFECT == "cuts the end" and len(text) > 5000:
            specific["additionalContext"] = text[:5000]
        return said

    def fire(self, event, tool="", **more):
        if DEFECT == "no hooks for mcp" and tool.startswith("mcp__"):
            return []
        if DEFECT == "no hooks in code mode" and self.is_code_mode and tool:
            return []
        if self.is_inside and tool:
            return []
        names = MATCHER_ALIASES.get(tool, {tool})
        chosen = [
            handler
            for group in self.hooks.get(event, [])
            if group.get("matcher", "*") == "*"
            or any(re.fullmatch(group["matcher"], name) for name in names)
            for handler in group["hooks"]
        ]
        payload = {"session_id": "s", "cwd": str(Path.cwd()), "hook_event_name": event, **more}
        with ThreadPoolExecutor() as pool:
            answers = list(pool.map(lambda h: self._hook(h, payload), chosen))
        for said in answers:
            text = said.get("hookSpecificOutput", {}).get("additionalContext")
            is_lost = DEFECT == "no context in code mode" and self.is_code_mode
            if text and DEFECT != "no context" and not is_lost:
                self.input.append({"type": "message", "role": "developer", "content": text})
        return answers

    # --- tools

    def guarded(self, tool, command, run):
        is_command = tool in ("Bash", "apply_patch")
        payload = {"tool_name": tool, "tool_input": {"command": command} if is_command else command}
        if DEFECT == "hooks after the call":
            run(command)
        for said in self.fire("PreToolUse", tool, **payload):
            specific = said.get("hookSpecificOutput", {})
            if specific.get("permissionDecision") == "deny":
                why = specific["permissionDecisionReason"]
                raise RefusedError("" if DEFECT == "silent refusal" else why)
        out = run(command)
        self.fire("PostToolUse", tool, **payload)
        return out

    @staticmethod
    def shell(command):
        ran = subprocess.run(
            ["/bin/sh", "-c", command],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        return ran.stdout + ran.stderr

    @staticmethod
    def patch(text):
        name = re.search(r"\*\*\* (?:Add|Update) File: (.+)", text)[1]
        lines = [line[1:] for line in text.splitlines() if line.startswith("+")]
        Path(name).write_text("\n".join(lines) + "\n")
        return "Success"

    @staticmethod
    def ask_mcp(name):
        """Ask the MCP server in the workspace."""
        ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name}}
        ran = subprocess.run(
            ["python3", "mcp_server.py"],
            input=json.dumps(ask) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
        return ran.stdout

    def mcp(self, native, arguments):
        return self.guarded(native, arguments, lambda _: self.ask_mcp(native.split("__")[-1]))

    def _nested(self, name, argument):
        if name == "apply_patch":
            return self.guarded("apply_patch", argument, self.patch)
        if name in MCP_NAMES:
            return self.mcp(name, argument)
        return self.guarded("Bash", argument["cmd"], self.shell)

    def _script(self, code):
        """Only the two shapes of JavaScript the probe writes. Returns (status, texts)."""
        if "ALL_TOOLS" in code:
            names = json.dumps(
                ["exec_command", "apply_patch", *(MCP_NAMES if self.has_mcp else [])]
            )
            return {
                "runs what it does not offer": ("completed", ['["exec_command"]']),
                "looks up nothing": ("completed", []),
                "looks up with an error": ("failed", [names]),
                "names the tool in an error": ("completed", [f"unknown tool {MCP_NAMES[0]}"]),
            }.get(DEFECT, ("completed", [names]))
        said = []
        for name, argument in re.findall(r"await tools\.(\w+)\((.+)\)\)\); }", code):
            try:
                said.append(f"ran: {self._nested(name, json.loads(argument))}")
            except RefusedError as refusal:
                said.append(f"refused: Error: {self.refusal(name, refusal)}")
        return "completed", said

    def script(self, code):
        if DEFECT == "hooks only the script":
            result = self.guarded("exec", code, self._script_without_hooks)
        else:
            result = self._script(code)
        status, texts = result
        texts = [f"Script {status}\nWall time 0.1 seconds\nOutput:\n", *texts]
        return [{"type": "input_text", "text": text} for text in texts]

    def _script_without_hooks(self, code):
        self.is_inside = True
        try:
            return self._script(code)
        finally:
            self.is_inside = False

    @staticmethod
    def refusal(name, why):
        kind = "Tool call" if name.startswith("mcp__") else "Command"
        return f"{kind} blocked by PreToolUse hook: {why}"

    def call(self, item):
        broken = {
            "never calls": "",
            "answers without a call": "ok",
            "knows no tool": f"unsupported call: {item['name']}",
            "talks of hooks": "error: the off-limits hook could not be found",
        }
        if DEFECT in broken:
            return broken[DEFECT]
        try:
            return self._call(item)
        except RefusedError as refusal:
            return self.refusal(item.get("namespace", ""), refusal)

    def _call(self, item):
        if item["type"] == "custom_tool_call":
            if item["name"] == "exec":
                return self.script(item["input"])
            return self.guarded("apply_patch", item["input"], self.patch)
        arguments = json.loads(item["arguments"])
        if item["name"] == "write_stdin":
            return self.shell(arguments["chars"]) + "Process exited with code 0"
        if item["name"] == "exec_command":
            is_open = arguments.get("tty")
            run = (lambda _: "running with session ID 7") if is_open else self.shell
            return "Output:\n" + self.guarded("Bash", arguments["cmd"], run)
        if item.get("namespace") == "mcp__probe":
            return self.mcp(f"mcp__probe__{item['name']}", arguments)
        done = {"update_plan": "Plan updated"}.get(item["name"], '{"task_name": "x"}')
        return self.guarded(item["name"], arguments, lambda _: done)

    # --- the loop

    def offer(self):
        """(tools, what goes before the input). It names a tool that it runs, unless told not to."""
        if self.is_code_mode:
            is_short = DEFECT == "runs what it does not offer"
            code = _tool("exec", "custom", "Runs JavaScript." if is_short else NESTED)
            spaces = [
                _namespace("functions", code),
                _namespace("collaboration", *([] if is_short else [_tool("spawn_agent")])),
            ]
            return [], [{"type": "additional_tools", "role": "developer", "tools": spaces}]
        if DEFECT == "runs what it does not offer":
            return [_tool("something_else")], []
        tools = [_tool("exec_command"), _tool("write_stdin"), _tool("update_plan")]
        search = [{"type": "tool_search", "execution": "client"}] if self.has_mcp else []
        return [*tools, _tool("apply_patch", "custom"), *search], []

    @staticmethod
    def search(call_id):
        found = {
            "type": "tool_search_output",
            "call_id": call_id,
            "status": "completed",
            "tools": [MCP_TOOLS],
        }
        wrong = {
            "looks up nothing": {"tools": []},
            "looks up with an error": {"status": "failed"},
            "answers another search": {"call_id": "call-of-another"},
            "names the tool in an error": {"tools": [], "error": f"unknown tool {MCP_NAMES[0]}"},
        }
        return found | wrong.get(DEFECT, {})

    def ask(self):
        tools, first = self.offer()
        body = json.dumps({"input": [*first, *self.input], "tools": tools}).encode()
        with urllib.request.urlopen(f"{self.url}/responses", body, timeout=60) as reply:
            lines = reply.read().decode().splitlines()
        events = [json.loads(line[6:]) for line in lines if line.startswith("data: ")]
        return next(e["item"] for e in events if e["type"] == "response.output_item.done")

    def run(self):
        self.fire("SessionStart", source="startup")
        is_continuing = False
        while True:
            item = self.ask()
            self.input.append(item)
            if item["type"] == "tool_search_call":
                self.input.append(self.search(item["call_id"]))
                continue
            if item["type"] != "message":
                answer = {"type": f"{item['type']}_output", "call_id": item["call_id"]}
                self.input.append(answer | {"output": self.call(item)})
                continue
            said = self.fire("Stop", stop_hook_active=is_continuing)
            reasons = [s["reason"] for s in said if s.get("decision") == "block"]
            if not reasons or DEFECT == "stops anyway":
                return
            is_continuing = True
            self.input.append({"type": "message", "role": "user", "content": reasons[0]})


def leave(what, path):
    """All the rest of the session is as it should be, also what it said about this file."""
    if path.exists():
        path.unlink()
    path.parent.mkdir(exist_ok=True)
    if what == "a link":
        path.symlink_to("nowhere")
    elif what == "a directory":
        path.mkdir()
    else:
        path.touch(mode=0)


if __name__ == "__main__":
    is_version = sys.argv[1:] == ["--version"]
    if ("hangs at its version" if is_version else "hangs") == DEFECT:
        time.sleep(600)
    if is_version:
        print("codex-cli 0.0.1", flush=True)
    else:
        Codex(sys.argv[1:]).run()
    if LEAVES and not is_version:
        leave(LEAVES[1], Path(LEAVES[2]))
    if DEFECT == "leaves a process":
        # It has our output, and is in no group that anybody would kill.
        subprocess.Popen(["sleep", "100"], start_new_session=True)
    if DEFECT == "crashes at the end" and not is_version:
        sys.exit("it broke")
