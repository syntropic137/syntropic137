"""Load the real Pi extension in Node and call the handlers it registers."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from typing import TYPE_CHECKING

import pytest
from recipe_fixtures import ALLOW, CONTEXT, DENY, GUARD, STOP, compile_for

from syn_recipe.capabilities import Harness

if TYPE_CHECKING:
    from pathlib import Path

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

# Stands in for Pi: collects the handlers, then calls them with the events it is given.
# A handler that throws is reported as {"threw": true}, which Pi treats as a block.
FAKE_PI = """
const { default: extension } = await import(process.argv[2]);
const handlers = {};
extension({ on: (name, handler) => (handlers[name] = handler) });
const results = [];
for (const [name, event] of JSON.parse(process.argv[3])) {
  const ctx = { cwd: process.cwd(), sessionManager: { getSessionId: () => "s1" } };
  try {
    results.push((await handlers[name](event, ctx)) ?? null);
  } catch {
    results.push({ threw: true });
  }
}
console.log(JSON.stringify(results));
"""
SHELL: JsonObject = {"toolName": "bash", "input": {"command": "ls"}}


def node() -> str:
    """Node runs TypeScript directly from 22.6 on."""
    found = shutil.which("node")
    if found:
        out = subprocess.run([found, "--version"], capture_output=True, text=True, check=True)
        version = re.match(r"v(\d+)\.(\d+)", out.stdout)
        if version and (int(version[1]), int(version[2])) >= (22, 6):
            return found
    pytest.skip("needs node 22.6 or newer")


def pi(
    tmp_path: Path, hook: JsonObject, script: str, *events: tuple[str, JsonObject], broken: str = ""
) -> list[JsonValue]:
    program = node()
    compiled = compile_for(tmp_path, Harness.PI, [hook], script)
    if broken:
        file = compiled.bundle / "pi/handlers.json"
        config = json.loads(file.read_text())
        config["handlers"][0]["command"] = broken
        file.write_text(json.dumps(config))
    fake = tmp_path / "fake-pi.mjs"
    fake.write_text(FAKE_PI)
    extension = str(compiled.bundle / "pi/extension.ts")
    done = subprocess.run(
        [program, "--experimental-strip-types", str(fake), extension, json.dumps(events)],
        capture_output=True,
        text=True,
        cwd=compiled.workspace,
        timeout=90,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_a_refused_call_is_blocked(tmp_path: Path) -> None:
    assert pi(tmp_path, GUARD, DENY, ("tool_call", SHELL)) == [
        {"block": True, "reason": "guard: no"}
    ]


def test_an_allowed_call_goes_ahead(tmp_path: Path) -> None:
    assert pi(tmp_path, GUARD, ALLOW, ("tool_call", SHELL)) == [None]


@pytest.mark.parametrize("broken", ["exit 1", "echo nonsense", "/nonexistent/guard"])
def test_a_guard_whose_shell_command_breaks_throws(tmp_path: Path, broken: str) -> None:
    assert pi(tmp_path, GUARD, ALLOW, ("tool_call", SHELL), broken=broken) == [{"threw": True}]


def test_context_is_added_to_the_result(tmp_path: Path) -> None:
    note = DENY.replace('"reason": "no"', '"context": "hi"')
    event = SHELL | {"content": [{"type": "text", "text": "out"}], "structuredContent": {"a": 1}}
    assert pi(tmp_path, CONTEXT, note, ("tool_result", event)) == [
        {
            "content": [{"type": "text", "text": "out"}, {"type": "text", "text": "[note] hi"}],
            "structuredContent": {"a": 1},
        }
    ]


def test_a_stop_hook_continues_twice_then_lets_go(tmp_path: Path) -> None:
    settle: tuple[str, JsonObject] = ("agent_before_settle", {"entries": []})
    prompt: tuple[str, JsonObject] = ("before_agent_start", {"messageType": "user"})
    results = pi(tmp_path, STOP, DENY, prompt, settle, settle, settle, prompt, settle)
    assert [isinstance(r, dict) and r.get("continue") for r in results] == [
        False,
        True,
        True,
        False,
        False,
        True,
    ]
