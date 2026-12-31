"""The files in ``--agent-home`` that hold a login: never in a fingerprint, and gone after a trial."""

from __future__ import annotations

import os
import shutil
from typing import TYPE_CHECKING

from syn_recipe.bundle import tree_digest
from syn_recipe.capabilities import Harness

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

# With all that is below them.
LOGINS: Mapping[Harness, tuple[str, ...]] = {
    # code.claude.com/docs/en/authentication: the login, and the profiles.
    Harness.CLAUDE: (".claude/.credentials.json", ".config/anthropic"),
    # login/src/auth/storage.rs in Codex's source, tag rust-v0.179.0.
    Harness.CODEX: (".codex/auth.json",),
    # Its documentation names only the keyring of the system. So any file there may be a login.
    Harness.ANTIGRAVITY: (".gemini",),
}
# antigravity.google/docs/cli-reference and rules. These are settings all the same.
_SETTINGS = (".gemini/antigravity-cli/settings.json", ".gemini/GEMINI.md")


def _both(home: Path, names: tuple[str, ...]) -> set[Path]:
    """Any of them may be a link."""
    return {path for name in names for path in (home / name, (home / name).resolve())}


def _is_login(home: Path, path: Path) -> bool:
    places = _both(home, tuple(name for names in LOGINS.values() for name in names))
    return any(
        at.is_relative_to(place)
        for at in {path, path.resolve()} - _both(home, _SETTINGS)
        for place in places
    )


def describe(home: Path) -> dict[str, str | list[str]]:
    """Its settings by content, and its logins only by name: they may be renewed."""
    logins = sorted(
        str(path.relative_to(home))
        for path in home.rglob("*")
        if not path.is_dir() and _is_login(home, path)
    )
    return {
        "settings": tree_digest(home, skip=lambda path: _is_login(home, path)),
        "logins": logins,
    }


def _folders(home: Path) -> Iterator[Path]:
    yield home
    for folder, folders, _ in os.walk(home):
        yield from (path for name in folders if not (path := home / folder / name).is_symlink())


def clear(out: Path) -> None:
    """Remove the homes of all trials in ``out``, of which none may be running.

    Whole, because a program can copy its login, and an agent can too.
    """
    for home in out.glob("trials/*/home"):
        for folder in _folders(home):
            # The agent can have closed it. Each before `os.walk` looks into it.
            folder.chmod(0o700)
        shutil.rmtree(home)
