"""A directory that this process writes and the workspace's agent only reads (ADR-081 D7).

It lies beside the workspace directories, never inside one, so it is in no diff and no output.
The container gets it as a read-only mount when it is created, because nothing can be mounted
later. It is empty then: what goes in depends on what is found in the container.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path

from agentic_isolation import MountConfig

from syn_shared.workspace_paths import RECIPE_HOOKS_MOUNT

logger = logging.getLogger(__name__)

#: Under the workspaces root, which is the only place the create guard lets a mount come from.
RECIPE_HOOKS_DIRNAME = ".recipe-hooks"


@dataclass(frozen=True)
class RecipeHooksDir:
    """One workspace's directory, by the path of this process and by that of the Docker host."""

    here: Path
    on_host: Path

    @classmethod
    def make(cls, workspace_id: str, base: str, host_base: str | None) -> RecipeHooksDir:
        name = Path(RECIPE_HOOKS_DIRNAME) / workspace_id
        made = cls(Path(base) / name, Path(host_base or base) / name)
        made.here.mkdir(parents=True)
        for path in (made.here.parent, made.here):
            # Whatever our umask is: the container's user is another one.
            path.chmod(0o755)
        return made

    @property
    def mount(self) -> MountConfig:
        return MountConfig(self.on_host, str(RECIPE_HOOKS_MOUNT), read_only=True)

    def remove(self) -> None:
        remove_recipe_hooks(str(self.here.parent.parent), self.here.name)


def remove_recipe_hooks(base: str, workspace_id: str) -> None:
    """For a workspace whose container is gone. Nothing in there is anybody's work."""
    here = Path(base) / RECIPE_HOOKS_DIRNAME / workspace_id
    shutil.rmtree(here, ignore_errors=True)
    if here.exists():
        logger.warning("The hooks of a recipe are left in %s, which can be deleted", here)
