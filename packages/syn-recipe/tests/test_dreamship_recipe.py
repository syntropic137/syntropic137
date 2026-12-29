"""The DreamShip OS recipe: what each agent asks for, and that its guard holds in a repository."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from syn_recipe.capabilities import Harness
from syn_recipe.jobs.registry import asked_for
from syn_recipe.loader import load_recipe
from syn_recipe.runtime.hook_dispatch import Hook, matches, read_event

pytestmark = pytest.mark.unit

RECIPE = Path(__file__).parents[3] / "recipes/dreamship-implement"
AGENTS = sorted(path.stem for path in (RECIPE / "agents").iterdir())


@pytest.mark.parametrize("agent", AGENTS)
def test_every_agent_asks_for_the_build_service(agent: str) -> None:
    assert [tool.ref for tool in asked_for(load_recipe(RECIPE), agent)] == ["build-service"]


def test_there_is_an_agent_for_each_flagship_harness() -> None:
    named = {yaml.safe_load((RECIPE / f"agents/{a}.yaml").read_text())["harness"] for a in AGENTS}
    assert named == {"claude", "codex", "antigravity"} <= {str(h) for h in Harness}


def _guards(agent: str, tool: str, **args: str) -> list[str]:
    """The hooks before a tool call that the dispatcher would run for it."""
    recipe = load_recipe(RECIPE)
    harness = yaml.safe_load((RECIPE / f"agents/{agent}.yaml").read_text())["harness"]
    if harness == "antigravity":
        payload = {"cwd": "/w", "toolCall": {"name": tool, "args": args}}
    else:
        payload = {"cwd": "/w", "tool_name": tool, "tool_input": args}
    event = read_event(harness, "pre-tool", payload)
    hooks = [
        Hook(
            id=hook.id,
            event=hook.event.value,
            tools=tuple(kind.value for kind in hook.match.tools) if hook.match else (),
            paths=tuple(hook.match.paths) if hook.match else (),
            argv=(),
            effect=hook.effect.value,
            on_failure=hook.on_failure.value,
            timeout_s=1,
            max_continuations=0,
        )
        for hook in recipe.hooks.hooks
    ]
    return [hook.id for hook in hooks if matches(hook, event, "/w")]


@pytest.mark.parametrize("agent", AGENTS)
def test_the_guard_leaves_every_listed_tool_usable(agent: str) -> None:
    listed = yaml.safe_load((RECIPE / f"agents/{agent}.yaml").read_text())["tools"]
    patch = "*** Begin Patch\n*** Update File: src/a.rs\n*** End Patch"
    for tool in {*listed} - {"build-service"}:
        # Whatever name each harness uses for the file.
        args = {"command": patch} if tool == "apply_patch" else {"file_path": "/w/src/a.rs"}
        assert _guards(agent, tool, **args) == [], tool


@pytest.mark.parametrize(
    ("agent", "tool"),
    [("main", "Write"), ("main", "MultiEdit"), ("antigravity", "replace_file_content")],
)
def test_the_guard_sees_an_edit_of_a_protected_file(agent: str, tool: str) -> None:
    assert _guards(agent, tool, file_path="/w/.github/workflows/a.yml") == ["off-limits"]


def _ask(event: dict[str, object], cwd: Path) -> dict[str, str]:
    done = subprocess.run(
        [RECIPE / "tools/off-limits/off_limits.py"],
        input=json.dumps(event),
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(done.stdout)


@pytest.mark.parametrize("is_committed", [True, False])
@pytest.mark.parametrize(
    ("path", "decision"),
    [
        (".github/workflows/new.yml", "deny"),
        ("harness/sensors/baseline.json", "deny"),
        (".github/other.md", "allow"),
    ],
)
def test_what_a_shell_wrote_is_seen_at_the_end(
    tmp_path: Path, path: str, decision: str, is_committed: bool
) -> None:
    def git(*args: str) -> None:
        who = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    assert _ask({"event": "stop"}, tmp_path)["decision"] == "allow"
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text("x")
    if is_committed:
        git("add", "-A")
        git("commit", "-q", "-m", "mine")
    assert _ask({"event": "stop"}, tmp_path)["decision"] == decision


@pytest.mark.skipif(os.geteuid() == 0, reason="nothing is closed to root")
def test_a_closed_directory_hides_no_new_file(tmp_path: Path) -> None:
    who = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
    for args in (("init", "-q"), ("commit", "-q", "--allow-empty", "-m", "base")):
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True)
    closed = tmp_path / ".github/workflows"
    closed.mkdir(parents=True)
    (closed / "new.yml").write_text("x")
    closed.chmod(0)
    try:
        assert _ask({"event": "stop"}, tmp_path)["decision"] == "deny"
    finally:
        closed.chmod(0o755)


def test_a_mark_in_the_index_hides_no_change(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        who = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
        subprocess.run(["git", *who, *args], cwd=tmp_path, check=True, capture_output=True)

    baseline = tmp_path / "harness/sensors/baseline.json"
    baseline.parent.mkdir(parents=True)
    baseline.write_text("1")
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    assert _ask({"event": "stop"}, tmp_path)["decision"] == "allow"
    git("update-index", "--assume-unchanged", "harness/sensors/baseline.json")
    baseline.write_text("2")
    assert _ask({"event": "stop"}, tmp_path)["decision"] == "deny"


def test_an_edit_is_refused_with_the_way_out(tmp_path: Path) -> None:
    event = {"event": "pre-tool", "tool": {"paths": ["harness/sensors/baseline.json"]}}
    said = _ask(event, tmp_path)
    assert said["decision"] == "deny"
    assert "say so in your answer" in said["reason"]
