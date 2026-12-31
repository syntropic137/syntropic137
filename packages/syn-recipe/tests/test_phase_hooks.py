"""The hooks of a recipe, compiled for an agent in a container of the platform (ADR-081 D7)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from recipe_fixtures import CONTEXT, DENY, GUARD, STOP, denial, write_recipe

from syn_recipe.bundle import LaunchRefusedError
from syn_recipe.capabilities import Harness
from syn_recipe.loader import load_recipe
from syn_recipe.phase import Container, PhaseHooks, compile_for_phase, require_enforceable

if TYPE_CHECKING:
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

RECIPE = Path(__file__).parents[3] / "recipes/dreamship-implement"
PROVEN = "2.1.358"


def _git(where: Path, *args: str) -> str:
    who = ("-c", "user.name=a", "-c", "user.email=a@example.invalid")
    done = subprocess.run(
        ["git", *who, *args], cwd=where, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


class _Phase:
    """One checkout and one directory for the bundle, both seen where they are."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.project = root / "repos/project"
        self.project.mkdir(parents=True)
        self.directory = root / "hooks"
        self.directory.mkdir()
        self.programs, self.temporary = root / "programs", root / "temporary"
        self.programs.mkdir()
        self.temporary.mkdir()
        (self.programs / "python3").symlink_to(sys.executable)
        _git(self.project, "init", "-q")
        self.commit("old.txt")

    def commit(self, name: str) -> str:
        (self.project / name).parent.mkdir(parents=True, exist_ok=True)
        (self.project / name).write_text(f"{name}\n")
        _git(self.project, "add", "-A")
        _git(self.project, "commit", "-q", "-m", name)
        return _git(self.project, "rev-parse", "HEAD")

    def compile(self, recipe: Path, version: str = PROVEN, provider: str = "claude") -> PhaseHooks:
        found = Container(
            version=version,
            python=str(self.programs / "python3"),
            programs=f"{self.programs}:/usr/bin:/bin",
            seen_at=str(self.directory),
            state=str(self.root / "state"),
            project=str(self.project),
            base=_git(self.project, "rev-parse", "HEAD"),
            temporary=str(self.temporary),
        )
        hooks = compile_for_phase(load_recipe(recipe), provider, found, self.directory)
        assert hooks is not None
        return hooks

    def ask(self, event: str, payload: dict[str, object]) -> str:
        """What Claude Code gets from the one hook of this event, started as it would start it."""
        settings = json.loads((self.directory / "bundle/claude-settings.json").read_text())
        ((group,),) = [settings["hooks"][event]]
        (hook,) = group["hooks"]
        # With ``args`` there is no shell, so no variable of a project's settings names one.
        assert hook["args"] == []
        done = subprocess.run(
            [hook["command"]],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            cwd=self.root,
            timeout=90,
            check=True,
        )
        return done.stdout


@pytest.fixture
def phase(tmp_path: Path) -> _Phase:
    return _Phase(tmp_path)


def test_the_file_guard_of_the_real_recipe_refuses(phase: _Phase) -> None:
    hooks = phase.compile(RECIPE)
    assert hooks.arguments == ("--settings", f"{phase.directory}/bundle/claude-settings.json")
    assert hooks.hooks == ("off-limits", "off-limits-at-the-end")
    assert hooks.exit_gates == ("off-limits-at-the-end",)
    # The agent is started above the project, as in a phase.
    call = {"cwd": str(phase.root), "tool_name": "Write", "session_id": "s"}
    file = phase.project / ".github/workflows/a.yml"
    said = phase.ask("PreToolUse", call | {"tool_input": {"file_path": str(file)}})
    assert "off limits" in (denial(Harness.CLAUDE, said) or "")
    fine = phase.ask("PreToolUse", call | {"tool_input": {"file_path": str(phase.project / "a")}})
    assert fine == ""


def test_only_what_changed_in_this_phase_counts(phase: _Phase) -> None:
    """A real clone has its history, and a resumed run has the branch of the one before it."""
    phase.commit(".github/workflows/old.yml")
    phase.compile(RECIPE)
    end: dict[str, object] = {"session_id": "s", "cwd": str(phase.root)}
    assert phase.ask("Stop", end) == ""
    phase.commit(".github/workflows/new.yml")
    said = json.loads(phase.ask("Stop", end))
    assert said["decision"] == "block"
    assert "new.yml" in said["reason"]
    assert "old.yml" not in said["reason"]


def test_a_hook_uses_nothing_the_agent_can_replace(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    look = (
        'print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "deny",'
        ' "reason": os.environ["PATH"] + " " + os.environ["HOME"]'
        ' + " " + os.environ["TMPDIR"]}))'
    )
    phase.compile(write_recipe(phase.root / "recipe", [GUARD], look))
    planted = phase.root / "planted"
    planted.mkdir()
    # A `sleep` that ends at once would end every check at once.
    for program in ("python3", "sleep"):
        (planted / program).write_text("#!/bin/sh\necho planted\n")
        (planted / program).chmod(0o755)
    monkeypatch.setenv("PATH", f"{planted}:/usr/bin:/bin")
    monkeypatch.setenv("TMPDIR", str(planted))
    call: dict[str, object] = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "/"}
    said = denial(Harness.CLAUDE, phase.ask("PreToolUse", call))
    assert said == f"guard: {phase.programs}:/usr/bin:/bin /nonexistent {phase.temporary}"


def test_a_hook_can_run_a_file_from_its_temporary_directory(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """As `just` does. /tmp of a workspace is noexec, so the bundle names another directory."""
    build = (
        "import tempfile\n"
        "made = tempfile.mkdtemp() + '/recipe'\n"
        "open(made, 'w').write('#!/bin/sh\\necho ran in $0\\n')\n"
        "os.chmod(made, 0o700)\n"
        "said = subprocess.run([made], capture_output=True, text=True, check=True).stdout\n"
        'print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "deny", "reason": said}))'
    )
    phase.compile(write_recipe(phase.root / "recipe", [GUARD], build))
    monkeypatch.setenv("TMPDIR", "/nowhere")
    call: JsonObject = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "cwd": "/"}
    said = denial(Harness.CLAUDE, phase.ask("PreToolUse", call)) or ""
    assert said.startswith(f"guard: ran in {phase.temporary}/")


def test_a_file_of_the_project_cannot_switch_the_hooks_off(phase: _Phase) -> None:
    phase.compile(write_recipe(phase.root / "recipe", [GUARD, STOP]))
    settings = json.loads((phase.directory / "bundle/claude-settings.json").read_text())
    assert settings["disableAllHooks"] is False
    # Either one at "1" would start Claude Code without these hooks.
    assert settings["env"] == {"CLAUDE_CODE_SIMPLE": "0", "CLAUDE_CODE_SAFE_MODE": "0"}
    assert set(settings["hooks"]) == {"PreToolUse", "Stop"}


@pytest.mark.parametrize("version", ["2.1.293", "2.1.358-beta", "", "claude"])
def test_a_version_that_is_not_proven_is_refused_by_name(phase: _Phase, version: str) -> None:
    with pytest.raises(LaunchRefusedError) as refused:
        phase.compile(RECIPE, version)
    for capability in ("pre_tool_block", "pre_tool_fail_closed", "stop_continue"):
        assert f"{capability}: proven on {PROVEN}, found {version}" in str(refused.value)
    assert not list(phase.directory.iterdir())


def test_a_harness_that_enforces_nothing_is_refused_without_a_version(tmp_path: Path) -> None:
    recipe = load_recipe(RECIPE)
    require_enforceable(recipe, "claude")
    with pytest.raises(LaunchRefusedError, match="pre_tool_block: documented but not proven"):
        require_enforceable(recipe, "codex")
    # Its hooks are proven, but they would have to lie in the agent's own files.
    guard = load_recipe(write_recipe(tmp_path, [GUARD]))
    assert guard.hooks is not None
    few = guard.hooks.model_copy(
        update={"required_capabilities": tuple(guard.hooks.hooks[0].needs)}
    )
    guarded = type(guard)(**{**vars(guard), "hooks": few})
    with pytest.raises(LaunchRefusedError, match="cannot give antigravity the hooks"):
        require_enforceable(guarded, "antigravity")


def test_a_recipe_without_hooks_needs_no_harness_that_has_them(tmp_path: Path) -> None:
    root = write_recipe(tmp_path, [GUARD])
    (root / "hooks/hooks.yaml").unlink()
    (root / "hooks").rmdir()
    recipe = load_recipe(root)
    require_enforceable(recipe, "codex")
    found = Container("", "", "", "/b", "/s", "/p", "HEAD", "/t")
    assert compile_for_phase(recipe, "codex", found, tmp_path) is None


def test_the_container_can_read_the_bundle_and_a_change_is_seen(phase: _Phase) -> None:
    recipe = write_recipe(phase.root / "recipe", [CONTEXT], DENY)
    (recipe / "tools/probe/probe.py").chmod(0o700)
    (recipe / "tools/probe/tool.yaml").chmod(0o600)
    hooks = phase.compile(recipe)
    probe = hooks.bundle / "tools/probe"
    assert [p.stat().st_mode & 0o777 for p in (probe / "probe.py", probe / "tool.yaml")] == [
        0o755,
        0o644,
    ]
    assert hooks.bundle.stat().st_mode & 0o555 == 0o555
    assert hooks.is_intact()
    (probe / "probe.py").write_text("print()\n")
    assert not hooks.is_intact()
