"""Port for the instructions, tools and hooks that an agent recipe gives a phase (ADR-082).

WHY THIS IS A PORT. A phase only names a recipe. Reading one, deciding whether the operator
registered its tools, and answering an agent that uses them is the work of ``syn_recipe``, which
the domain knows nothing about. The domain decides when the tools exist: from when the workspace
is ready until the phase ends.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

from syn_domain.contexts._shared.start_refusal import WorkflowNotStartableError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from contextlib import AbstractAsyncContextManager

    from syn_adapters.workspace_backends.service.managed_workspace import ManagedWorkspace


@dataclass(frozen=True)
class RecipeRequest:
    """A phase whose agent is about to start."""

    recipe: str
    phase_id: str
    #: Chooses the recipe's agent: the one written for this harness.
    provider: str
    #: Full URL of the one repository that is checked out.
    repository_url: str
    #: Whether its agent may start the other CLI, which would run without the recipe's hooks.
    may_delegate: bool = False


@dataclass(frozen=True)
class AppliedHooks:
    """The hooks that the agent runs under (ADR-081 D7)."""

    recipe: str
    #: Of the harness, as it was found in the workspace.
    harness_version: str
    #: Identifies the bundle that was made for this phase.
    digest: str
    hooks: tuple[str, ...]
    #: The checks that should decide after the agent has ended. Nothing runs them yet.
    exit_gates_not_run: tuple[str, ...]


@dataclass(frozen=True)
class ServedRecipe:
    """What the agent gets, for as long as it is served."""

    instructions: str
    #: The agent's whole PATH, the directory of its tools included.
    search_path: str
    #: What the harness's command line needs in addition, for the hooks.
    arguments: tuple[str, ...] = ()
    #: None if the recipe has no hooks. Hooks that cannot be applied are a refusal.
    hooks: AppliedHooks | None = None
    #: Told each time an agent's process has been seen, so that no record claims one too early.
    on_launch: Callable[[], Awaitable[None]] | None = None


class RecipeUnavailableError(WorkflowNotStartableError):
    """The phase cannot have the recipe it names. The message says why."""


class RecipeToolsPort(Protocol):
    async def require(self, recipe: str, provider: str) -> None:
        """Raise ``RecipeUnavailableError`` if a phase of this provider cannot have the recipe."""
        ...

    def serve(
        self, request: RecipeRequest, workspace: ManagedWorkspace
    ) -> AbstractAsyncContextManager[ServedRecipe]:
        """Answer the agent's tools until the block ends.

        Raises ``RecipeUnavailableError`` before the agent starts if they would not work.
        """
        ...
