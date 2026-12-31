"""A directory that this process writes and the workspace's agent only reads (ADR-081 D7).

It lies beside the workspace directories, never inside one, so it is in no diff and no output.
The container gets it as a read-only mount when it is created, because nothing can be mounted
later. It is empty then: what goes in depends on what is found in the container.

Below ``.recipe-hooks`` the platform's ids and the names of workspace directories never meet:

- ``hooks/<id>`` is that directory, the only one of these that a container sees;
- ``owners/<id>`` is a file with the name of the workspace's directory;
- ``links/<name of the workspace's directory>`` is a link whose text is the id.

Whoever made it removes it by its id. The reclaimer has only the name, and has to prove the rest.
Both work in directories that were opened without following a link.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from agentic_isolation import MountConfig

from syn_shared.workspace_paths import RECIPE_HOOKS_MOUNT

if TYPE_CHECKING:
    from collections.abc import Iterator

logger = logging.getLogger(__name__)

#: Under the workspaces root, which is the only place the create guard lets a mount come from.
RECIPE_HOOKS_DIRNAME = ".recipe-hooks"
_HOOKS, _OWNERS, _LINKS = "hooks", "owners", "links"
_LONGEST_NAME = 4096


@dataclass(frozen=True)
class RecipeHooksDir:
    """One workspace's directory, by the path of this process and by that of the Docker host."""

    here: Path
    on_host: Path
    # The name of the link to it, once the workspace has a directory.
    link: str | None = None

    @classmethod
    def make(cls, workspace_id: str, base: str, host_base: str | None) -> RecipeHooksDir:
        name = Path(RECIPE_HOOKS_DIRNAME) / _HOOKS / workspace_id
        made = cls(Path(base) / name, Path(host_base or base) / name)
        made.here.mkdir(parents=True)
        root = made.here.parent.parent
        for beside in (_OWNERS, _LINKS):
            (root / beside).mkdir(exist_ok=True)
        for path in (root, made.here.parent, made.here):
            # Whatever our umask is: the container's user is another one.
            path.chmod(0o755)
        return made

    @property
    def mount(self) -> MountConfig:
        return MountConfig(self.on_host, str(RECIPE_HOOKS_MOUNT), read_only=True)

    @property
    def _root(self) -> Path:
        return self.here.parent.parent

    def linked_from(self, workspace_dir: str) -> RecipeHooksDir:
        """Findable by the name of the workspace's directory, all that the reclaimer knows.

        The provider makes up that name with the container, for which this has to exist already.
        """
        name = Path(workspace_dir).name
        if not _is_plain(name):
            return self
        try:
            with _opened(self._root) as places:
                _write_owner(places, self.here.name, name)
                os.symlink(self.here.name, name, dir_fd=places.links)
        except OSError:
            logger.warning("If the API is killed, nobody will remove %s", self.here)
            return self
        return replace(self, link=name)

    def remove(self) -> None:
        """By whoever made it, once the container is gone: nothing is looked up by a name."""
        try:
            with _opened(self._root) as places:
                _delete(places, self.here.name, self.link)
        except OSError as err:
            logger.warning(
                "The hooks of a recipe are left in %s, which can be deleted: %s", self.here, err
            )


def reclaim_recipe_hooks(base: str, workspace_dir: str) -> None:
    """For a workspace whose directory was deleted, by the name which that had.

    Only a link of that name leads to hooks, and only a record that names the workspace proves
    that they are its own. If anything else is found, a person has to look.
    """
    root = Path(base) / RECIPE_HOOKS_DIRNAME
    if not _is_plain(workspace_dir):
        logger.warning("No hooks are removed for the workspace name %r", workspace_dir)
        return
    try:
        with _opened(root) as places:
            _reclaim(places, workspace_dir)
    except FileNotFoundError:
        return  # most workspaces have none
    except OSError as err:
        logger.warning("Hooks for %s are left in %s: %s", workspace_dir, root, err)


@dataclass(frozen=True)
class _Places:
    """The three directories, open."""

    hooks: int
    owners: int
    links: int


@contextlib.contextmanager
def _opened(root: Path) -> Iterator[_Places]:
    with (
        _directory(str(root)) as top,
        _directory(_HOOKS, top) as hooks,
        _directory(_OWNERS, top) as owners,
        _directory(_LINKS, top) as links,
    ):
        yield _Places(hooks, owners, links)


@contextlib.contextmanager
def _directory(name: str, inside: int | None = None) -> Iterator[int]:
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=inside)
    try:
        yield fd
    finally:
        os.close(fd)


def _reclaim(places: _Places, name: str) -> None:
    workspace_id = os.readlink(name, dir_fd=places.links)
    if not _is_plain(workspace_id):
        logger.warning("The link of %s leads to no id; it is left", name)
    elif not _exists(places.hooks, workspace_id):
        logger.warning("The link of %s led to no hooks and is removed", name)
        _unlink(places.links, name)
    elif _owner(places, workspace_id) != name:
        logger.warning("No record says that %s are the hooks of %s", workspace_id, name)
    else:
        _delete(places, workspace_id, name)


def _delete(places: _Places, workspace_id: str, link: str | None) -> None:
    """The hooks first: while any are left, so is what leads to them."""
    with contextlib.suppress(FileNotFoundError):
        # Refuses a link, and anything else that is no directory.
        shutil.rmtree(workspace_id, dir_fd=places.hooks)
    if _exists(places.hooks, workspace_id):
        raise OSError(f"something else was deleting {workspace_id} at the same time")
    _unlink(places.owners, workspace_id)
    if link is not None:
        _unlink(places.links, link)


def _is_plain(name: str) -> bool:
    """One component of a path, which leads neither up nor nowhere."""
    return name not in ("", ".", "..") and "/" not in name


def _exists(directory: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return True


def _write_owner(places: _Places, workspace_id: str, name: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    with os.fdopen(os.open(workspace_id, flags, 0o600, dir_fd=places.owners), "w") as record:
        record.write(name)


def _owner(places: _Places, workspace_id: str) -> str | None:
    """What the record says, if it is a file. A pipe must not make us wait for a writer."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(workspace_id, flags, dir_fd=places.owners)
    except OSError:
        return None
    try:
        found = os.fstat(fd)
        # With a second name it could be the record of another workspace.
        if not stat.S_ISREG(found.st_mode) or found.st_nlink != 1:
            return None
        return os.read(fd, _LONGEST_NAME).decode(errors="replace")
    finally:
        os.close(fd)


def _unlink(directory: int, name: str) -> None:
    with contextlib.suppress(OSError):
        os.unlink(name, dir_fd=directory)
