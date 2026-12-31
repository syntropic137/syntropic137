"""A phase's recipe has hooks: they are there for the agent, or there is no agent (ADR-081 D7).

The container is a directory of this host, and ``claude`` is an answer, never a program.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, cast

import pytest
from test_job_tools import Setup

from syn_api.services import recipe_hooks
from syn_api.services.recipe_tools import RecipeTools
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    RecipeRequest,
    RecipeUnavailableError,
)
from syn_recipe.evals.trees import git

if TYPE_CHECKING:
    from collections.abc import Iterator
    from contextlib import AbstractAsyncContextManager

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import ServedRecipe
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(os.geteuid() == 0, reason="nothing is out of reach for root"),
]

REAL = Path(__file__).parents[3] / "recipes/dreamship-implement"
PROVEN = "2.1.358 (Claude Code)"
REQUEST = RecipeRequest(
    recipe="recipe",
    phase_id="implement",
    provider="claude",
    repository_url="https://github.com/octo/repo.git",
)


@dataclass(frozen=True)
class _Isolation:
    host_workspace_path: str
    recipe_hooks_dir: str | None


@dataclass(frozen=True)
class _Said:
    exit_code: int
    stdout: str


class _Phase:
    """A workspace whose recipe has the hooks of the real one."""

    execution_id = "exec-1"

    def __init__(self, root: Path) -> None:
        operator = Setup(root)
        operator.agent("harness: claude\ntools: [Bash, builder]")
        (operator.recipe / "SYSTEM.md").write_text("Work.\n")
        for part in ("hooks", "tools/off-limits"):
            shutil.copytree(REAL / part, operator.recipe / part)
        self.recipe, self.shared = operator.recipe, root / "shared"
        self.project = self.shared / "repos/repo"
        self.project.parent.mkdir(parents=True)
        subprocess.run(["git", "clone", "-q", operator.clone, self.project], check=True)
        self.hooks, self.records = root / "hooks", root / "records"
        self.hooks.mkdir()
        self.version = _Said(0, PROVEN)
        self.isolation_handle = _Isolation(str(self.shared), str(self.hooks))
        self.tools = RecipeTools(root, operator.registry, self.records)

    async def execute(self, command: list[str], *, timeout_seconds: int) -> _Said:
        if command == ["claude", "--version"]:
            return self.version
        assert command[0] != "claude"
        here = [word.replace("/workspace", str(self.shared)) for word in command]
        done = await asyncio.to_thread(
            subprocess.run,
            here,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
        return _Said(done.returncode, done.stdout)

    def serve(self, request: RecipeRequest = REQUEST) -> AbstractAsyncContextManager[ServedRecipe]:
        return self.tools.serve(request, cast("ManagedWorkspace", self))

    def ask(self, served: ServedRecipe, event: str, payload: JsonObject) -> str:
        """Start the hook as Claude Code would, from the file that it is given."""
        flag, file = served.arguments
        assert flag == "--settings"
        ((group,),) = [json.loads(Path(file).read_text())["hooks"][event]]
        (hook,) = group["hooks"]
        assert hook["args"] == []
        done = subprocess.run(
            [hook["command"]],
            input=json.dumps({"session_id": "s", "cwd": str(self.shared)} | payload),
            capture_output=True,
            text=True,
            check=True,
            timeout=90,
        )
        return done.stdout

    def record(self) -> JsonObject:
        (file,) = self.records.glob("*/hooks.json")
        return json.loads(file.read_text())


@pytest.fixture
def phase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_Phase]:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    phase = _Phase(tmp_path)
    monkeypatch.setattr(recipe_hooks, "RECIPE_HOOKS_MOUNT", PurePosixPath(phase.hooks))
    monkeypatch.setattr(recipe_hooks, "RECIPE_HOOKS_STATE_DIR", PurePosixPath(tmp_path / "state"))
    monkeypatch.setattr(recipe_hooks, "WORKSPACE_REPOS_DIR", PurePosixPath(phase.shared / "repos"))
    monkeypatch.setattr(recipe_hooks, "WORKSPACE_TMPDIR", PurePosixPath(tmp_path))
    # Two directories that the agent cannot write to, and one between them that it can.
    first, mine, image = (tmp_path / name for name in ("first", "mine", "image"))
    for place in (first, mine, image):
        place.mkdir()
    for place in (mine, image):
        (place / "python3").symlink_to(sys.executable)
    (first / "claude").write_text("#!/bin/sh\nexit 99\n")
    (first / "claude").chmod(0o555)
    first.chmod(0o555)
    image.chmod(0o555)
    monkeypatch.setenv("PATH", f"{first}:{mine}:{image}:/usr/bin:/bin")
    yield phase
    first.chmod(0o755)
    image.chmod(0o755)


async def test_the_agent_works_under_the_hooks_of_its_recipe(phase: _Phase) -> None:
    before = git("status", "--porcelain", cwd=phase.project)
    async with phase.serve() as served:
        # Where nothing of it can end up in the agent's diff or outputs.
        assert not list(phase.shared.rglob("*settings*"))
        assert git("status", "--porcelain", cwd=phase.project) == before
        baseline = phase.project / "harness/sensors/baseline.json"
        edit: JsonObject = {"tool_name": "Edit", "tool_input": {"file_path": str(baseline)}}
        assert "off limits" in phase.ask(served, "PreToolUse", edit)
        assert phase.ask(served, "Stop", {}) == ""
        # What a shell wrote, and committed.
        baseline.parent.mkdir(parents=True)
        baseline.write_text("{}\n")
        git("add", "-A", cwd=phase.project)
        git("commit", "-q", "-m", "mine", cwd=phase.project)
        assert "baseline.json" in phase.ask(served, "Stop", {})
        assert phase.record()["stage"] == "compiled"
        await _started(served)
        assert phase.record()["stage"] == "agent_started"
        assert "intact_at_the_end" not in phase.record()
    assert served.hooks is not None
    assert phase.record() == {
        "recipe": "recipe",
        "harness_version": "2.1.358",
        "digest": served.hooks.digest,
        "hooks": ["off-limits", "off-limits-at-the-end"],
        "exit_gates_not_run": ["off-limits-at-the-end"],
        "stage": "ended",
        "intact_at_the_end": True,
    }


async def _started(served: ServedRecipe) -> None:
    assert served.on_launch is not None
    await served.on_launch()


async def test_without_an_agent_the_record_claims_nothing_about_one(phase: _Phase) -> None:
    async with phase.serve():
        pass
    shutil.rmtree(phase.shared / ".tools", ignore_errors=True)
    assert phase.record()["stage"] == "compiled"
    assert "intact_at_the_end" not in phase.record()


async def test_tools_that_do_not_open_leave_a_record_without_an_agent(
    phase: _Phase, tmp_path: Path
) -> None:
    (tmp_path / "mine/tool").symlink_to("/bin/sh")
    with pytest.raises(RecipeUnavailableError, match=r"`tool` is .*/mine/tool in the workspace"):
        async with phase.serve():
            pytest.fail("the agent started")
    assert phase.record()["stage"] == "compiled"
    assert "intact_at_the_end" not in phase.record()


@pytest.mark.parametrize("before", ["mine", "mine/not/there/yet", "relative", ""])
async def test_no_agent_that_could_put_another_claude_before_the_checked_one(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, before: str
) -> None:
    """The one that was asked for its version is the one that every attempt starts."""
    before = f"{tmp_path}/{before}" if before.startswith("mine") else before
    monkeypatch.setenv("PATH", f"{before}:{os.environ['PATH']}")
    says = f"could put another `claude` into {before or '.'}, which"
    with pytest.raises(RecipeUnavailableError, match=re.escape(says)):
        async with phase.serve():
            pytest.fail("the agent started")
    if before.startswith("/"):
        # Without hooks there is nothing to get around.
        shutil.rmtree(phase.recipe / "hooks")
        async with phase.serve():
            pass


async def test_no_agent_that_could_write_to_claude_itself(phase: _Phase, tmp_path: Path) -> None:
    (tmp_path / "first/claude").chmod(0o755)
    with pytest.raises(RecipeUnavailableError, match="could put another `claude`"):
        async with phase.serve():
            pytest.fail("the agent started")


async def test_a_program_the_agent_can_replace_runs_no_hook(
    phase: _Phase, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    async with phase.serve() as served:
        settings = (phase.hooks / "bundle/start/0").read_text()
        assert served.arguments[1] == f"{phase.hooks}/bundle/claude-settings.json"
        assert f"PATH={tmp_path}/first:{tmp_path}/image:/usr/bin:/bin" in settings
        assert f"{tmp_path}/mine" not in settings
    (tmp_path / "mine/sh").symlink_to("/bin/sh")
    monkeypatch.setenv("PATH", f"{tmp_path}/first:{tmp_path}/mine")
    phase.hooks.joinpath("bundle").rename(tmp_path / "old")
    with pytest.raises(RecipeUnavailableError, match="no python3 that the agent cannot replace"):
        async with phase.serve():
            pytest.fail("the agent started")


@pytest.mark.parametrize(
    ("said", "found"),
    [
        (_Said(0, "2.1.293 (Claude Code)"), "2.1.293"),
        (_Said(0, ""), "no version"),
        (_Said(127, PROVEN), "no version"),
    ],
)
async def test_an_unproven_version_gets_no_agent(phase: _Phase, said: _Said, found: str) -> None:
    phase.version = said
    says = f"pre_tool_block: proven on 2.1.358, found {found}"
    with pytest.raises(RecipeUnavailableError, match=says):
        async with phase.serve():
            pytest.fail("the agent started")
    assert not list(phase.hooks.iterdir())
    assert not list(phase.records.glob("*/hooks.json"))
    # The same without hooks is as it was.
    shutil.rmtree(phase.recipe / "hooks")
    async with phase.serve() as served:
        assert (served.arguments, served.hooks) == ((), None)


async def test_codex_is_refused_before_there_is_a_workspace(phase: _Phase) -> None:
    agent = "name: other\nharness: codex\ntools: [builder]\n"
    (phase.recipe / "agents/other.yaml").write_text(agent)
    await phase.tools.require("recipe", "claude")
    with pytest.raises(RecipeUnavailableError, match="pre_tool_block: documented but not proven"):
        await phase.tools.require("recipe", "codex")
    shutil.rmtree(phase.recipe / "hooks")
    await phase.tools.require("recipe", "codex")


async def test_no_agent_without_a_place_it_cannot_write_to(phase: _Phase) -> None:
    phase.isolation_handle = replace(phase.isolation_handle, recipe_hooks_dir=None)
    with pytest.raises(RecipeUnavailableError, match="no place for them"):
        async with phase.serve():
            pytest.fail("the agent started")


async def test_no_agent_that_may_start_another_one_without_the_hooks(phase: _Phase) -> None:
    with pytest.raises(RecipeUnavailableError, match="may delegate to another CLI"):
        async with phase.serve(replace(REQUEST, may_delegate=True)):
            pytest.fail("the agent started")


async def test_a_changed_bundle_is_in_the_record(
    phase: _Phase, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        async with phase.serve() as served:
            await _started(served)
            (phase.hooks / "bundle/hooks.json").write_text("{}")
    assert phase.record()["intact_at_the_end"] is False
    assert "were changed while it ran" in caplog.text


async def test_a_second_attempt_has_a_bundle_of_its_own(phase: _Phase, tmp_path: Path) -> None:
    """A retry or a resumed run has a new workspace, and what is there now is where it starts."""
    async with phase.serve():
        pass
    (phase.project / ".github/workflows").mkdir(parents=True)
    (phase.project / ".github/workflows/a.yml").write_text("on: push\n")
    git("add", "-A", cwd=phase.project)
    git("commit", "-q", "-m", "the first attempt", cwd=phase.project)
    (tmp_path / "new").mkdir()
    phase.isolation_handle = replace(phase.isolation_handle, recipe_hooks_dir=str(tmp_path / "new"))
    shutil.rmtree(phase.shared / ".tools", ignore_errors=True)
    async with phase.serve():
        said = json.loads((tmp_path / "new/bundle/hooks.json").read_text())
        assert said["base"] == git("rev-parse", "HEAD", cwd=phase.project)
