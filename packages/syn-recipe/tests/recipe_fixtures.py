"""Build small recipes, and the payloads each harness really sends."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

import yaml

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import HarnessAdapter, Layout, NativeConfig
from syn_recipe.bundle import Launch, compile_recipe
from syn_recipe.capabilities import Harness, Support, Tier
from syn_recipe.loader import RecipeExtensions, load_recipe
from syn_recipe.manifest import Capability

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from syn_recipe.manifest import Hook
    from syn_recipe.runtime.hook_dispatch import JsonObject

ALLOW = 'print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "allow"}))'
DENY = 'print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "deny", "reason": "no"}))'

# Long enough for a loaded CI host. Only a test about hanging uses a short one.
_PATIENT_MS = 30_000

GUARD: JsonObject = {
    "id": "guard",
    "event": "pre-tool",
    "match": {"tools": ["shell"]},
    "run": {"tool": "probe"},
    "effect": "block",
    "on_failure": "deny",
    "timeout_ms": _PATIENT_MS,
}
CONTEXT: JsonObject = {
    "id": "note",
    "event": "post-tool",
    "match": {"tools": ["shell"]},
    "run": {"tool": "probe"},
    "effect": "context",
    "on_failure": "warn",
    "timeout_ms": _PATIENT_MS,
}
STOP: JsonObject = {
    "id": "finish",
    "event": "stop",
    "run": {"tool": "probe"},
    "effect": "continue",
    "on_failure": "warn",
    "timeout_ms": _PATIENT_MS,
    "max_continuations": 2,
    "verify_after_exit": True,
}


@dataclass(frozen=True)
class AssumeProven:
    """An adapter whose claims are taken as proven, to test everything after that check."""

    real: HarnessAdapter

    @property
    def harness(self) -> Harness:
        return self.real.harness

    @property
    def support(self) -> Mapping[Capability, Support]:
        return {c: Support(Tier.ENFORCED, "assumed", probed_on="0") for c in Capability}

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        return self.real.compile(hooks, layout)


def write_recipe(root: Path, hooks: list[JsonObject], script: str = ALLOW) -> Path:
    documents: dict[str, JsonObject] = {
        "recipe.yaml": {"name": "t", "version": "0.0.1", "default_agent": "main"},
        "hooks/hooks.yaml": {
            "schema": "apss.recipe-hooks/v1",
            "required_capabilities": [c.value for c in Capability],
            "hooks": list(hooks),
        },
        "tools/probe/tool.yaml": {
            "name": "probe",
            "command": "./probe.py",
            "protocol": "subprocess",
        },
    }
    for name, document in documents.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump(document))
    tool = root / "tools/probe/probe.py"
    tool.write_text(
        "#!/usr/bin/env python3\nimport json, os, subprocess, sys, time\n"
        f"event = json.load(sys.stdin)\n{script}\n"
    )
    tool.chmod(0o755)
    return root


@dataclass(frozen=True)
class Compiled:
    recipe: RecipeExtensions
    launch: Launch
    layout: Layout
    bundle: Path
    workspace: Path
    state: Path


def compile_for(
    tmp_path: Path, harness: Harness, hooks: list[JsonObject], script: str = ALLOW
) -> Compiled:
    recipe = load_recipe(write_recipe(tmp_path / "recipe", hooks, script))
    bundle, workspace, state = tmp_path / "bundle", tmp_path / "work space", tmp_path / "state"
    workspace.mkdir()
    layout = Layout(str(bundle), str(state), str(workspace), python=sys.executable)
    launch = compile_recipe(
        recipe,
        AssumeProven(ADAPTERS[harness]),
        layout,
        installed_version="1",
        bundle_dir=bundle,
        workspace_dir=workspace,
    )
    return Compiled(recipe, launch, layout, bundle, workspace, state)


_NATIVE = {
    Harness.CLAUDE: {"pre-tool": "PreToolUse", "post-tool": "PostToolUse", "stop": "Stop"},
}
_NATIVE[Harness.CODEX] = _NATIVE[Harness.ANTIGRAVITY] = _NATIVE[Harness.CLAUDE]


def commands(compiled: Compiled, harness: Harness, event: str) -> list[str]:
    """The commands the harness would run for this event, read from its own config file."""
    if harness is Harness.PI:
        handlers = json.loads((compiled.bundle / "pi/handlers.json").read_text())["handlers"]
        return [h["command"] for h in handlers if h["event"] == event]
    if harness is Harness.ANTIGRAVITY:
        file = compiled.workspace / ".agents/hooks.json"
        events = json.loads(file.read_text())["syn-recipe"]
    else:
        name = "claude-settings.json" if harness is Harness.CLAUDE else "codex-home/hooks.json"
        events = json.loads((compiled.bundle / name).read_text())["hooks"]
    entries = events.get(_NATIVE[harness].get(event, event), [])
    return [h["command"] for e in entries for h in e.get("hooks", [e])]


def run_hook(command: str, payload: JsonObject, cwd: Path, shell: str = "/bin/sh") -> str:
    result = subprocess.run(
        [shell, "-c", command],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=cwd,
        timeout=90,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def shell_payload(harness: Harness, command: str, cwd: Path) -> JsonObject:
    """What each harness sends for a shell call. Claude's and agy's are from live captures."""
    if harness is Harness.ANTIGRAVITY:
        return {
            "conversationId": "s1",
            "cwd": str(cwd),
            "hookEventName": "PreToolUse",
            "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": command}},
        }
    return {
        "session_id": "s1",
        "cwd": str(cwd),
        "hook_event_name": "PreToolUse",
        "tool_name": "bash" if harness is Harness.PI else "Bash",
        "tool_input": {"command": command},
        "tool_use_id": "t1",
    }


def denial(harness: Harness, output: str) -> str | None:
    """The refusal text, read the way this harness reads it."""
    if not output:
        return None
    answer = json.loads(output)
    if harness is Harness.PI:
        return answer.get("deny")
    if harness is Harness.ANTIGRAVITY:
        return answer["reason"] if answer.get("decision") == "deny" else None
    specific = answer.get("hookSpecificOutput", {})
    if specific.get("permissionDecision") != "deny":
        return None
    return specific["permissionDecisionReason"]
