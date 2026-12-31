"""A directory that this process writes and the workspace's agent only reads (ADR-081 D7).

It lies beside the workspace directories, never inside one, so it is in no diff and no output.
The container gets it as a read-only mount when it is created, because nothing can be mounted
later. It is empty then: what goes in depends on what is found in the container.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
from dataclasses import dataclass, replace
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
    # The name of the link to it, once the workspace has a directory.
    link: str | None = None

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

    def linked_from(self, workspace_dir: str) -> RecipeHooksDir:
        """Findable by the name of the workspace's directory, all that the reclaimer knows.

        The provider makes up that name with the container, for which this has to exist already.
        """
        name = Path(workspace_dir).name
        if not _is_plain(name):
            return self
        try:
            # Beside it, not in it: the agent sees nothing of this, and the bundle stays as it is.
            _record_of(self.here).write_text(name)
            (self.here.parent / name).symlink_to(self.here.name)
        except OSError:
            logger.warning("If the API is killed, nobody will remove %s", self.here)
            return self
        return replace(self, link=name)

    def remove(self) -> None:
        remove_recipe_hooks(str(self.here.parent.parent), self.link or self.here.name)


def remove_recipe_hooks(base: str, name: str) -> None:
    """For a workspace whose container is gone, by the name of its directory or by its id.

    Nothing in there is anybody's work. But it deletes one directory directly below ours or none,
    and through a link only the one whose record names this workspace. Else a person has to look.
    """
    root = Path(base) / RECIPE_HOOKS_DIRNAME
    if not _is_plain(name) or root.is_symlink():
        logger.warning("No hooks are removed for the workspace name %r in %s", name, root)
        return
    entry = root / name
    if entry.is_symlink():
        _remove_through(entry)
    elif entry.is_dir():
        _remove(entry)


def _remove_through(entry: Path) -> None:
    target = str(entry.readlink())
    here = entry.parent / target
    if _is_plain(target) and not here.is_symlink() and not here.exists():
        logger.warning("The link %s led to no hooks and is removed", entry)
        _unlink(entry)
    elif (
        _is_plain(target) and not here.is_symlink() and here.is_dir() and _owner(here) == entry.name
    ):
        _remove(here)
    else:
        logger.warning("The link %s does not lead to hooks of its workspace; it is left", entry)


def _is_plain(name: str) -> bool:
    """One component of a path, which leads neither up nor nowhere."""
    return name not in ("", ".", "..") and "/" not in name


def _record_of(here: Path) -> Path:
    return here.with_name(f"{here.name}.owner")


def _owner(here: Path) -> str | None:
    """The name of the workspace's directory, as `linked_from` wrote it down."""
    try:
        return _record_of(here).read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _remove(here: Path) -> None:
    owner = _owner(here)
    shutil.rmtree(here, ignore_errors=True)
    if here.exists():
        logger.warning("The hooks of a recipe are left in %s, which can be deleted", here)
        return
    _unlink(_record_of(here))
    if owner is not None and _is_plain(owner):
        link = here.with_name(owner)
        if link.is_symlink() and str(link.readlink()) == here.name:
            _unlink(link)


def _unlink(path: Path) -> None:
    with contextlib.suppress(OSError):
        path.unlink()
