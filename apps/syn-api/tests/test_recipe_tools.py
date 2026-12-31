"""A phase's recipe, served for real: a git checkout, a socket, and a fake build tool (ADR-082)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast

import pytest
from test_job_tools import Setup

from syn_api.services import recipe_tools
from syn_api.services.recipe_tools import (
    RecipeTools,
    get_recipe_tools,
    require_servable_recipes,
    usable_recipe_tools,
)
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    RecipeRequest,
    RecipeUnavailableError,
)
from syn_recipe.evals.trees import git

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_domain.contexts.orchestration import WorkflowTemplateAggregate
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import ServedRecipe

pytestmark = pytest.mark.unit

REQUEST = RecipeRequest(
    recipe="recipe",
    phase_id="implement",
    provider="claude",
    repository_url="https://github.com/octo/repo.git",
)


@dataclass(frozen=True)
class _Isolation:
    host_workspace_path: str | None
    recipe_hooks_dir: str | None = None


@dataclass(frozen=True)
class _Done:
    passed: list[str]
    repo: str
    base: str


@dataclass
class _Said:
    exit_code: int
    stdout: str


class _Workspace:
    """Runs a command here, with ``/workspace`` meaning the shared directory."""

    execution_id = "exec-1"

    def __init__(self, shared: Path) -> None:
        self.shared = shared
        self.isolation_handle = _Isolation(str(shared))

    async def execute(self, command: list[str], *, timeout_seconds: int) -> _Said:
        return await asyncio.to_thread(self.run, command, timeout_seconds)

    def run(self, command: list[str], limit_s: int = 60) -> _Said:
        here = [word.replace("/workspace", str(self.shared)) for word in command]
        done = subprocess.run(here, capture_output=True, text=True, check=False, timeout=limit_s)
        return _Said(done.returncode, done.stdout)


class _Host:
    """What the operator set up, and one workspace with the project checked out."""

    def __init__(self, root: Path) -> None:
        self.operator = Setup(root)
        self.operator.agent("harness: claude\ntools: [Bash, builder]")
        (self.operator.recipe / "SYSTEM.md").write_text("Build with `tool`.\n")
        self.project = root / "shared/repos/repo"
        self.project.parent.mkdir(parents=True)
        subprocess.run(["git", "clone", "-q", self.operator.clone, self.project], check=True)
        self.workspace = _Workspace(root / "shared")
        self.records = root / "records"
        self.tools = RecipeTools(root, self.operator.registry, self.records)

    def serve(self, request: RecipeRequest = REQUEST) -> AbstractAsyncContextManager[ServedRecipe]:
        return self.tools.serve(request, cast("ManagedWorkspace", self.workspace))

    def record(self) -> tuple[Path, _Done]:
        (place,) = self.records.iterdir()
        done = json.loads((place / "job/job.json").read_text())
        return place, _Done(done["passed"], done["repo"], done["base"])


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Host:
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    return _Host(tmp_path)


async def test_the_agent_builds_its_files_and_the_record_stays(host: _Host) -> None:
    build = ["/workspace/.tools/tool", "builder", "test", "package=core"]
    async with host.serve() as served:
        assert served.instructions.startswith("Build with `tool`.")
        assert "/workspace/.tools/tool" in served.instructions
        # Last, so that nothing in it stands in for a program of the image.
        rest, _, last = served.search_path.rpartition(":")
        assert last == "/workspace/.tools"
        assert rest
        assert (served.arguments, served.hooks) == ((), None)
        assert (await host.workspace.execute(build, timeout_seconds=60)).exit_code == 1
        (host.project / "value.txt").write_text("good\n")
        assert (await host.workspace.execute(build, timeout_seconds=60)).exit_code == 0
    place, done = host.record()
    assert done.passed == ["builder test core"]
    assert (done.repo, done.base) == ("octo/repo", git("rev-parse", "HEAD", cwd=host.project))
    about = json.loads((place / "about.json").read_text())
    assert about == {
        "execution": "exec-1",
        "phase": "implement",
        "recipe": "recipe",
        "agent": "main",
    }
    # The history of a large project is not kept once for every phase.
    assert not (place / "clone").exists()


async def test_a_phase_that_fails_leaves_a_record(host: _Host) -> None:
    with pytest.raises(ZeroDivisionError):
        async with host.serve():
            raise ZeroDivisionError
    assert host.record()[1].passed == []


class _Held:
    """A step in a thread that has begun, and goes on only when it may."""

    def __init__(self) -> None:
        self.begun, self.may_go_on = asyncio.Event(), threading.Event()
        self._loop = asyncio.get_running_loop()

    def wait(self) -> None:
        self._loop.call_soon_threadsafe(self.begun.set)
        assert self.may_go_on.wait(60)


@pytest.mark.parametrize("step", ["opening", "closing"])
async def test_a_phase_that_is_cancelled_keeps_its_workspace_until_its_tools_have_ended(
    host: _Host, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    from syn_recipe.jobs import live

    held = _Held()
    if step == "opening":
        copy = live.copy_history
        monkeypatch.setattr(live, "copy_history", lambda *a: (held.wait(), copy(*a))[1])
    else:
        close = host.tools._close
        monkeypatch.setattr(host.tools, "_close", lambda *a: (held.wait(), close(*a))[1])
    at_the_end: list[bool] = []

    async def phase() -> None:
        try:
            async with host.serve():
                pass
        finally:
            # From here on, the workspace would be removed.
            at_the_end.append((host.record()[0] / "clone").exists())

    task = asyncio.create_task(phase())
    await held.begun.wait()
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0.05)
    assert not task.done()
    held.may_go_on.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert at_the_end == [False]
    assert host.workspace.run(["/workspace/.tools/tool"]).exit_code != 0


async def test_a_workspace_that_cannot_reach_the_socket_gets_no_agent(
    host: _Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(recipe_tools, "_IN_WORKSPACE", "/workspace/elsewhere")
    real = host.workspace.run

    def without(command: list[str], limit_s: int = 60) -> _Said:
        return _Said(3, "") if "elsewhere" in command[0] else real(command, limit_s)

    monkeypatch.setattr(host.workspace, "run", without)
    with pytest.raises(RecipeUnavailableError, match="cannot reach the tools"):
        async with host.serve():
            pytest.fail("the agent started")


async def test_an_image_with_a_tool_of_its_own_gets_no_agent(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The instructions say `tool`, and what is in the image comes first."""
    (tmp_path / "image").mkdir()
    other = tmp_path / "image/tool"
    other.write_text("#!/bin/sh\n")
    other.chmod(0o755)
    monkeypatch.setenv("PATH", f"{other.parent}:{os.environ['PATH']}")
    with pytest.raises(RecipeUnavailableError, match=f"`tool` is {other} in the workspace"):
        async with host.serve():
            pytest.fail("the agent started")
    other.unlink()
    shutil.rmtree(host.workspace.shared / ".tools", ignore_errors=True)
    async with host.serve():
        pass


@pytest.mark.parametrize("spelling", ["with a slash at the end", "with a dot", "through a link"])
async def test_the_client_may_be_found_under_another_name_of_its_directory(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spelling: str
) -> None:
    tools = host.workspace.shared / ".tools"
    (tmp_path / "link").symlink_to(tools)
    # Some shells drop a second slash, and none the dot.
    names = {"with a slash at the end": f"{tools}/", "with a dot": f"{tools}/."}
    first = names.get(spelling, str(tmp_path / "link"))
    monkeypatch.setenv("PATH", f"{first}:{os.environ['PATH']}")
    async with host.serve():
        found = host.workspace.run(["sh", "-c", "command -v tool"]).stdout.strip()
        assert found.startswith(first)


async def test_a_link_to_the_client_reaches_the_tools(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The socket is beside the client, and not beside the link."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/tool").symlink_to(host.workspace.shared / ".tools/tool")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    async with host.serve():
        listed = host.workspace.run(["tool"])
        assert listed.exit_code == 0
        assert "builder" in listed.stdout


async def test_the_client_has_to_answer_by_its_bare_name(
    host: _Host, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A second name of the same file, but in a directory without the socket."""
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    real = host.workspace.run

    def linked_first(command: list[str], limit_s: int = 60) -> _Said:
        client, other = host.workspace.shared / ".tools/tool", tmp_path / "bin/tool"
        if client.exists() and not other.exists():
            os.link(client, other)
        return real(command, limit_s)

    monkeypatch.setattr(host.workspace, "run", linked_first)
    with pytest.raises(RecipeUnavailableError, match="cannot reach the tools"):
        async with host.serve():
            pytest.fail("the agent started")
    assert (tmp_path / "bin/tool").exists()


async def test_a_workspace_elsewhere_is_refused(host: _Host) -> None:
    host.workspace.isolation_handle = _Isolation(None)
    with pytest.raises(RecipeUnavailableError, match="on this host"):
        async with host.serve():
            pytest.fail("the agent started")


async def test_a_project_that_brings_its_own_tools_is_refused(host: _Host) -> None:
    (host.workspace.shared / ".tools").mkdir()
    with pytest.raises(RecipeUnavailableError, match="cannot be served"):
        async with host.serve():
            pytest.fail("the agent started")
    assert not list(host.records.glob("*/clone"))


# --- before a run exists --------------------------------------------------------


@dataclass(frozen=True)
class _Phase:
    phase_id: str
    recipe: str | None
    provider: str | None


@dataclass(frozen=True)
class _Workflow:
    phases: list[_Phase]


def _workflow(recipe: str | None, provider: str | None = None) -> WorkflowTemplateAggregate:
    phase = _Phase("implement", recipe, provider)
    return cast("WorkflowTemplateAggregate", _Workflow([phase]))


@pytest.fixture
def configured(host: _Host, monkeypatch: pytest.MonkeyPatch) -> _Host:
    monkeypatch.setenv("SYN_RECIPES_DIR", str(host.operator.root))
    monkeypatch.setenv("SYN_RECIPES_REGISTRY", str(host.operator.registry))
    monkeypatch.setenv("SYN_RECIPES_RECORDS_DIR", str(host.records))
    return host


@pytest.mark.usefixtures("configured")
async def test_a_workflow_whose_recipes_are_known_may_start() -> None:
    await require_servable_recipes(_workflow("recipe"))
    await require_servable_recipes(_workflow(None))


@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize(
    ("recipe", "provider", "says"),
    [("unknown", None, "unknown"), ("recipe", "codex", "for the harness codex, and has none")],
)
async def test_a_recipe_that_cannot_be_had_is_refused(
    recipe: str, provider: str | None, says: str
) -> None:
    with pytest.raises(RecipeUnavailableError, match=says) as caught:
        await require_servable_recipes(_workflow(recipe, provider))
    assert "phase 'implement'" in str(caught.value)


@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize("repositories", [0, 2])
async def test_a_run_without_exactly_one_repository_is_refused(repositories: int) -> None:
    await require_servable_recipes(_workflow("recipe"), 1)
    await require_servable_recipes(_workflow(None), repositories)
    with pytest.raises(RecipeUnavailableError, match="exactly one repository"):
        await require_servable_recipes(_workflow("recipe"), repositories)


async def test_a_tool_that_is_not_registered_is_refused(configured: _Host) -> None:
    configured.operator.register("example.other")
    with pytest.raises(RecipeUnavailableError, match=r"example\.build is not registered"):
        await require_servable_recipes(_workflow("recipe"))


async def test_without_recipes_only_a_phase_that_names_one_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SYN_RECIPES_DIR", raising=False)
    assert get_recipe_tools() is None
    await require_servable_recipes(_workflow(None))
    with pytest.raises(RecipeUnavailableError, match="has no recipes"):
        await require_servable_recipes(_workflow("recipe"))


async def test_a_bad_setting_stops_only_phases_with_a_recipe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SYN_RECIPES_DIR", "recipes")
    assert usable_recipe_tools() is None
    with pytest.raises(RecipeUnavailableError, match="absolute path"):
        await require_servable_recipes(_workflow("recipe"))
