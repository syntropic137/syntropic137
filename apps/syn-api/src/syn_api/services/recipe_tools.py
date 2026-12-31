"""Serve an agent recipe's tools and hooks to a phase, from outside its workspace (ADR-082).

The agent runs ``tool`` in its workspace. That talks to a socket in the directory that the
workspace and this process share, and ``syn_recipe`` answers it here: it commits a copy of the
agent's files to a clone that the agent cannot see, and lets the operator's registered tool build
that commit.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_api.services.recipe_hooks import HooksRecord, plan_hooks
from syn_domain.contexts.orchestration import (
    phases_the_resume_runs,
    require_recipe,
    require_recipes,
)
from syn_domain.contexts.orchestration.ports.RecipeToolsPort import (
    RecipeUnavailableError,
    ServedRecipe,
)
from syn_shared.agents import AgentProvider
from syn_shared.settings.recipes import RecipeSettings
from syn_shared.through_cancellation import see_through

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace
    from syn_api.services.recipe_hooks import HooksPlan
    from syn_domain.contexts.orchestration import WorkflowTemplateAggregate
    from syn_domain.contexts.orchestration.domain.aggregate_execution.commands import (
        StartResumeCommand,
    )
    from syn_domain.contexts.orchestration.ports.RecipeToolsPort import RecipeRequest
    from syn_recipe.loader import RecipeExtensions

logger = logging.getLogger(__name__)

# Beside the repositories, so it is never a part of what is built.
_CLIENT = ".tools"
_IN_WORKSPACE = f"/workspace/{_CLIENT}"
_PROBE_LIMIT_S = 60
# The bare name, with the agent's PATH, as the agent will call it. The file is compared, not how its
# path is written, and before it is run. The client itself ends with 0 to 3.
_ANOTHER_PROGRAM = 9
_CALL_BY_NAME = f"""
[ -e "$2/tool" ] || exit 3
PATH=$1; export PATH
command -v tool
[ "$(command -v tool)" -ef "$2/tool" ] || exit {_ANOTHER_PROGRAM}
exec tool
"""


@dataclass(frozen=True)
class _Chosen:
    recipe: RecipeExtensions
    agent: str
    instructions: str


class RecipeTools:
    """``RecipeToolsPort`` with the operator's own recipes and registry."""

    def __init__(self, recipes: Path, registry: Path, records: Path) -> None:
        self._recipes, self._registry, self._records = recipes, registry, records

    def choose(self, name: str, provider: str) -> _Chosen:
        """The recipe and its agent for this harness, with every tool as it was registered."""
        from syn_recipe.bundle import LaunchRefusedError
        from syn_recipe.jobs.registry import agent_for, settle
        from syn_recipe.loader import RecipeError, load_recipe
        from syn_recipe.phase import require_enforceable

        try:
            recipe = load_recipe(self._recipes / name)
            agent = agent_for(recipe, provider)
            settle(recipe, agent, self._registry)
            require_enforceable(recipe, provider)
            instructions = (recipe.root / "SYSTEM.md").read_text()
        except (RecipeError, LaunchRefusedError, OSError, UnicodeDecodeError) as err:
            msg = f"the recipe '{name}' cannot be used: {err}"
            raise RecipeUnavailableError(msg) from err
        return _Chosen(recipe, agent, instructions)

    async def require(self, recipe: str, provider: str) -> None:
        await asyncio.to_thread(self.choose, recipe, provider)

    @contextlib.asynccontextmanager
    async def serve(
        self, request: RecipeRequest, workspace: ManagedWorkspace
    ) -> AsyncIterator[ServedRecipe]:
        shared = workspace.isolation_handle.host_workspace_path
        if not shared or not Path(shared).is_dir():
            msg = "a recipe's tools need a workspace on this host, which shares a directory with us"
            raise RecipeUnavailableError(msg)
        chosen = await asyncio.to_thread(self.choose, request.recipe, request.provider)
        plan = await plan_hooks(chosen.recipe, request, workspace)
        python, search_path = await _look_inside(workspace)
        job = uuid.uuid4().hex
        about = {
            "execution": workspace.execution_id,
            "phase": request.phase_id,
            "recipe": request.recipe,
            "agent": chosen.agent,
        }
        serving = self._opened(chosen, request, Path(shared), python, job, about, plan)
        # In a thread, because git, builds and the end of the job take minutes.
        opening = asyncio.create_task(asyncio.to_thread(serving.__enter__))
        try:
            record = await asyncio.shield(opening)
            # Last: the agent can write there, and must not put a `claude` before the real one.
            search_path = f"{search_path}:{_IN_WORKSPACE}"
            await _require_an_answer(workspace, search_path)
            logger.info("Serving recipe %s to phase %s", request.recipe, request.phase_id)
            yield ServedRecipe(
                f"{chosen.instructions.strip()}\n\n`tool` is `{_IN_WORKSPACE}/tool`.",
                search_path,
                record.bundle.arguments if record else (),
                record.applied if record else None,
                record.agent_started if record else None,
            )
        finally:
            # Whoever is cancelled goes on to remove the workspace, which the job still reads.
            await see_through(self._end(opening, serving, job))

    async def _end(
        self,
        opening: asyncio.Task[HooksRecord | None],
        serving: contextlib.AbstractContextManager[HooksRecord | None],
        job: str,
    ) -> None:
        # A phase can be cancelled while its tools are still being opened.
        await asyncio.wait([opening])
        if opening.exception() is None:
            await asyncio.to_thread(self._close, serving, job)

    @contextlib.contextmanager
    def _opened(
        self,
        chosen: _Chosen,
        request: RecipeRequest,
        shared: Path,
        python: str,
        job: str,
        about: dict[str, str],
        plan: HooksPlan | None,
    ) -> Iterator[HooksRecord | None]:
        from syn_recipe.bundle import LaunchRefusedError
        from syn_recipe.evals.trees import GitError
        from syn_recipe.jobs.live import Live, copy_history, opened
        from syn_recipe.jobs.snapshot import Shared
        from syn_recipe.loader import RecipeError

        place = self._records / job
        place.mkdir(mode=0o700, parents=True)
        (place / "about.json").write_text(json.dumps(about) + "\n")
        url = request.repository_url.rstrip("/").removesuffix(".git")
        owner, name = url.split("/")[-2:]
        with contextlib.ExitStack() as until:
            until.callback(shutil.rmtree, place / "clone", ignore_errors=True)
            try:
                base = copy_history(shared / "repos" / name, url, place / "clone")
                record = self._compile(chosen, request, plan, name, base, place)
                live = Live(
                    recipe=chosen.recipe,
                    agent=chosen.agent,
                    registry=self._registry,
                    job=job,
                    repo=f"{owner}/{name}",
                    clone=place / "clone",
                    base=base,
                    files=Shared(shared, f"repos/{name}"),
                    client=shared / _CLIENT,
                    client_python=python,
                    out=place / "job",
                )
                until.enter_context(opened(live))
            except LaunchRefusedError as err:
                msg = f"the hooks of recipe '{request.recipe}' cannot be applied: {err}"
                raise RecipeUnavailableError(msg) from err
            except (GitError, RecipeError, OSError) as err:
                msg = f"the tools of recipe '{request.recipe}' cannot be served: {err}"
                raise RecipeUnavailableError(msg) from err
            yield record
            if record is not None:
                record.ended()

    @staticmethod
    def _compile(
        chosen: _Chosen,
        request: RecipeRequest,
        plan: HooksPlan | None,
        repository: str,
        base: str,
        place: Path,
    ) -> HooksRecord | None:
        from syn_recipe.phase import compile_for_phase

        if plan is None:
            return None
        container = plan.container(repository, base)
        hooks = compile_for_phase(chosen.recipe, request.provider, container, plan.directory)
        return HooksRecord(place, request, hooks) if hooks is not None else None

    def _close(
        self, serving: contextlib.AbstractContextManager[HooksRecord | None], job: str
    ) -> None:
        """The phase has ended either way, so what goes wrong now is for the operator to read."""
        try:
            serving.__exit__(None, None, None)
        except Exception:
            logger.exception("Recipe job %s did not end as it should; see its record", job)
        else:
            logger.info("Recipe job %s ended; its record is in %s", job, self._records / job)


async def _look_inside(workspace: ManagedWorkspace) -> tuple[str, str]:
    """The Python and the PATH that the agent will have."""
    script = 'command -v python3 && printf "%s" "$PATH"'
    said = await workspace.execute(["sh", "-c", script], timeout_seconds=_PROBE_LIMIT_S)
    python, _, search_path = said.stdout.partition("\n")
    if said.exit_code != 0 or not search_path:
        msg = "the workspace has no python3, which the program `tool` needs"
        raise RecipeUnavailableError(msg)
    return python, search_path.strip()


async def _require_an_answer(workspace: ManagedWorkspace, search_path: str) -> None:
    """Better known now than by the agent, whose instructions say `tool`.

    Some container runtimes do not let a socket through, and an image can have a `tool` of its own.
    """
    ask = ["sh", "-c", _CALL_BY_NAME, "sh", search_path, _IN_WORKSPACE]
    said = await workspace.execute(ask, timeout_seconds=_PROBE_LIMIT_S)
    if said.exit_code == _ANOTHER_PROGRAM:
        msg = (
            f"`tool` is {said.stdout.strip() or 'nothing'} in the workspace, and not the program "
            f"of the recipe, {_IN_WORKSPACE}/tool"
        )
        raise RecipeUnavailableError(msg)
    if said.exit_code != 0:
        msg = "the workspace cannot reach the tools of its recipe from inside"
        raise RecipeUnavailableError(msg)


def get_recipe_tools() -> RecipeTools | None:
    """None if this deployment has no recipes."""
    settings = RecipeSettings()
    if not settings.is_enabled:
        return None
    try:
        import syn_recipe  # noqa: F401 - the published image can lack it

        return RecipeTools(*settings.places())
    except (ImportError, ValueError) as err:
        msg = f"SYN_RECIPES_DIR is set, but recipes cannot be served: {err}"
        raise RecipeUnavailableError(msg) from err


def usable_recipe_tools() -> RecipeTools | None:
    """For a processor that also runs phases without a recipe, which a bad setting must not stop."""
    try:
        return get_recipe_tools()
    except RecipeUnavailableError:
        logger.exception("No phase can have a recipe")
        return None


async def require_servable_recipes(
    workflow: WorkflowTemplateAggregate, repositories: int | None = None
) -> None:
    """Raise ``RecipeUnavailableError`` before a run exists that could not have its recipes."""
    phases = [phase for phase in workflow.phases if phase.recipe is not None]
    # Not asked for without need, because a wrong setting is an error here.
    tools = get_recipe_tools() if phases else None
    for phase in phases:
        provider = phase.provider or AgentProvider.CLAUDE
        await require_recipe(tools, phase.phase_id, str(phase.recipe), provider, repositories)


async def require_recipes_of_resume(command: StartResumeCommand) -> None:
    """Raise ``RecipeUnavailableError`` for a resume whose phases could not have their recipes."""
    phases = [phase for phase in phases_the_resume_runs(command) if phase.recipe is not None]
    if phases:
        await require_recipes(get_recipe_tools(), phases, len(command.source_commits))
