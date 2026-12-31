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


class RefusedError(Exception):
    pass


class Codex:
    def __init__(self, argv):
        self.url = re.search(r'base_url="([^"]+)"', " ".join(argv))[1]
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
        return said

    def fire(self, event, tool="", **more):
        names = MATCHER_ALIASES.get(tool, {tool})
        chosen = [
            handler
            for group in self.hooks.get(event, [])
            if group.get("matcher", "*") == "*" or names & set(group["matcher"].split("|"))
            for handler in group["hooks"]
        ]
        payload = {"session_id": "s", "cwd": str(Path.cwd()), "hook_event_name": event, **more}
        with ThreadPoolExecutor() as pool:
            answers = list(pool.map(lambda h: self._hook(h, payload), chosen))
        for said in answers:
            text = said.get("hookSpecificOutput", {}).get("additionalContext")
            if text and DEFECT != "no context":
                self.input.append({"type": "message", "role": "developer", "content": text})
        return answers

    # --- tools

    def guarded(self, tool, command, run):
        payload = {"tool_name": tool, "tool_input": {"command": command}}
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

    def _script(self, code):
        """Only the one shape of JavaScript the probe writes."""
        call = re.search(r"await tools\.(\w+)\((.+)\)\)\); }", code)
        argument = json.loads(call[2])
        try:
            if call[1] == "apply_patch":
                return "ran: " + self.guarded("apply_patch", argument, self.patch)
            return "ran: " + self.guarded("Bash", argument["cmd"], self.shell)
        except RefusedError as refusal:
            return f"refused: Error: {refusal}"

    def call(self, item):
        try:
            if DEFECT == "never calls":
                return "unsupported call"
            if item["name"] == "exec_command":
                return self.guarded("Bash", json.loads(item["arguments"])["cmd"], self.shell)
            if item["name"] == "apply_patch":
                return self.guarded("apply_patch", item["input"], self.patch)
            if item["name"] == "exec":
                return self._script(item["input"])
        except RefusedError as refusal:
            return f"Command blocked by PreToolUse hook: {refusal}"
        return f"unsupported call: {item['name']}"

    # --- the loop

    def ask(self):
        tools = [{"type": "function", "name": "exec_command"}]
        body = json.dumps({"input": self.input, "tools": tools}).encode()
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
    if sys.argv[1:] == ["--version"]:
        print("codex-cli 0.0.1")
    else:
        Codex(sys.argv[1:]).run()
