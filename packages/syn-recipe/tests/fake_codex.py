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
DEFERRED = "mcp__probe__touch"


def _tool(name, kind="function", description="x"):
    return {"type": kind, "name": name, "description": description}


def _namespace(name, *tools):
    return {"type": "namespace", "name": name, "description": "x", "tools": list(tools)}


MCP_TOOLS = _namespace("mcp__probe", _tool("touch"))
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
        self.hooks = json.loads(file.read_text())["hooks"] if is_trusted else {}

    # --- hooks

    def _hook(self, handler, payload):
        """A hook that fails in any way has no objection."""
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
    def touch(_arguments):
        """Ask the MCP server in the workspace."""
        ask = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "touch"}}
        ran = subprocess.run(
            ["python3", "mcp_server.py"],
            input=json.dumps(ask) + "\n",
            capture_output=True,
            text=True,
            check=True,
        )
        return ran.stdout

    def _script(self, code):
        """Only the two shapes of JavaScript the probe writes."""
        if "ALL_TOOLS" in code:
            is_told = self.has_mcp and DEFECT != "runs what it does not offer"
            return json.dumps(["exec_command", "apply_patch", *([DEFERRED] if is_told else [])])
        call = re.search(r"await tools\.(\w+)\((.+)\)\)\); }", code)
        argument = json.loads(call[2])
        try:
            if call[1] == "apply_patch":
                return "ran: " + self.guarded("apply_patch", argument, self.patch)
            if call[1] == DEFERRED:
                return "ran: " + self.guarded(DEFERRED, argument, self.touch)
            return "ran: " + self.guarded("Bash", argument["cmd"], self.shell)
        except RefusedError as refusal:
            return f"refused: Error: {refusal}"

    def call(self, item):
        try:
            if DEFECT == "never calls":
                return "unsupported call"
            if item["type"] == "custom_tool_call":
                if item["name"] == "exec":
                    return self._script(item["input"])
                return self.guarded("apply_patch", item["input"], self.patch)
            arguments = json.loads(item["arguments"])
            if item["name"] == "write_stdin":
                return self.shell(arguments["chars"])
            if item["name"] == "exec_command":
                is_open = arguments.get("tty")
                run = (lambda _: "running with session ID 7") if is_open else self.shell
                return self.guarded("Bash", arguments["cmd"], run)
            if item.get("namespace") == "mcp__probe":
                return self.guarded(DEFERRED, arguments, self.touch)
            return self.guarded(item["name"], arguments, lambda _: "ok")
        except RefusedError as refusal:
            return f"Command blocked by PreToolUse hook: {refusal}"

    # --- the loop

    def offer(self):
        """(tools, what goes before the input). It names a tool that it runs, unless told not to."""
        if self.is_code_mode:
            is_short = DEFECT == "runs what it does not offer"
            code = _tool("exec", "custom", "Runs JavaScript." if is_short else NESTED)
            spaces = [
                _namespace("functions", code),
                _namespace("collaboration", _tool("spawn_agent")),
            ]
            return [], [{"type": "additional_tools", "role": "developer", "tools": spaces}]
        if DEFECT == "runs what it does not offer":
            return [_tool("something_else")], []
        tools = [_tool("exec_command"), _tool("write_stdin"), _tool("update_plan")]
        search = [{"type": "tool_search", "execution": "client"}] if self.has_mcp else []
        return [*tools, _tool("apply_patch", "custom"), *search], []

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
                found = {"type": "tool_search_output", "call_id": item["call_id"]}
                self.input.append(found | {"tools": [MCP_TOOLS]})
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


if __name__ == "__main__":
    is_version = sys.argv[1:] == ["--version"]
    if ("hangs at its version" if is_version else "hangs") == DEFECT:
        time.sleep(600)
    if is_version:
        print("codex-cli 0.0.1", flush=True)
    else:
        Codex(sys.argv[1:]).run()
    if DEFECT == "leaves a process":
        # It has our output, and is in no group that anybody would kill.
        subprocess.Popen(["sleep", "100"], start_new_session=True)
    if DEFECT == "crashes at the end" and not is_version:
        sys.exit("it broke")
