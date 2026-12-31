"""A recipe's hooks for an agent that runs in a container of the platform (ADR-081 D7).

The caller runs outside the container. It has a directory that the container sees read-only, and
it writes the bundle there after it has measured the harness inside.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from syn_recipe.adapters import ADAPTERS
from syn_recipe.adapters.base import Layout, NativeConfig, as_json
from syn_recipe.bundle import (
    BundleChangedError,
    LaunchRefusedError,
    bundle_digest,
    compile_recipe,
    verify_bundle,
)
from syn_recipe.capabilities import Harness, refusals
from syn_recipe.runtime.hook_dispatch import as_object

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from syn_recipe.adapters.base import HarnessAdapter
    from syn_recipe.capabilities import Support
    from syn_recipe.loader import RecipeExtensions
    from syn_recipe.manifest import Capability, Hook

# The bundle is renamed into its place, which a mount point does not allow.
_BUNDLE = "bundle"
_NO_HOME = "/nonexistent"
_ANY_VERSION = "999999999"


@dataclass(frozen=True)
class BesideOtherSettings:
    """Claude Code with the settings of the user and the project loaded too.

    Hooks of all levels are added up, but one ``disableAllHooks`` in a project's file would switch
    every one off. What ``--settings`` says comes before those files.
    """

    real: HarnessAdapter

    @property
    def harness(self) -> Harness:
        return self.real.harness

    @property
    def support(self) -> Mapping[Capability, Support]:
        return self.real.support

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        native = self.real.compile(hooks, layout)
        (file,) = native.files
        settings = as_object(json.loads(file.content)) | {"disableAllHooks": False}
        return replace(native, files=(replace(file, content=as_json(settings)),))


# Only what a phase can hand over: arguments, and files of the bundle. The others also need an
# environment or files in the workspace.
_IN_A_PHASE: Mapping[Harness, HarnessAdapter] = {
    Harness.CLAUDE: BesideOtherSettings(ADAPTERS[Harness.CLAUDE]),
}


@dataclass(frozen=True)
class Container:
    """What was found in the container, and where it sees what this process writes."""

    version: str
    python: str
    # Only directories that the agent cannot write to.
    programs: str
    # Where the container sees the directory of the bundle.
    seen_at: str
    state: str
    project: str
    # The commit that is checked out before the agent starts.
    base: str


@dataclass(frozen=True)
class PhaseHooks:
    """A bundle that is in place, and what the harness has to be started with."""

    arguments: tuple[str, ...]
    version: str
    digest: str
    hooks: tuple[str, ...]
    exit_gates: tuple[str, ...]
    bundle: Path

    def is_intact(self) -> bool:
        try:
            verify_bundle(self.bundle, self.bundle, self.digest)
        except (BundleChangedError, OSError, ValueError):
            return False
        return True


def require_enforceable(recipe: RecipeExtensions, provider: str) -> None:
    """Refuse a recipe whose hooks this harness enforces on no version at all."""
    if recipe.hooks is None:
        return
    harness = Harness(provider)
    refused = refusals(recipe.hooks, ADAPTERS[harness].support, _ANY_VERSION)
    if refused:
        why = "; ".join(f"{r.capability}: {r.why}" for r in refused)
        msg = f"{harness} may not run the hooks of {recipe.root.name}: {why}"
        raise LaunchRefusedError(msg)
    if harness not in _IN_A_PHASE:
        msg = f"a phase cannot give {harness} the hooks of {recipe.root.name} yet"
        raise LaunchRefusedError(msg)


def compile_for_phase(
    recipe: RecipeExtensions, provider: str, container: Container, directory: Path
) -> PhaseHooks | None:
    """Put the bundle into ``directory``, or refuse. None if the recipe has no hooks."""
    if recipe.hooks is None:
        return None
    require_enforceable(recipe, provider)
    bundle = directory / _BUNDLE
    launch = compile_recipe(
        recipe,
        _IN_A_PHASE[Harness(provider)],
        Layout(
            bundle=f"{container.seen_at}/{_BUNDLE}",
            state=container.state,
            workspace=container.project,
            python=container.python,
            # Else the agent could put its own git, or a start-up file of Python, before a check.
            start=("/usr/bin/env", "-i", f"PATH={container.programs}", f"HOME={_NO_HOME}"),
            base=container.base,
        ),
        installed_version=container.version,
        bundle_dir=bundle,
        workspace_dir=bundle,
    )
    _let_everybody_read(bundle)
    return PhaseHooks(
        arguments=launch.argv,
        version=container.version,
        digest=bundle_digest(bundle),
        hooks=tuple(hook.id for hook in recipe.hooks.hooks),
        exit_gates=launch.exit_gates,
        bundle=bundle,
    )


def _let_everybody_read(bundle: Path) -> None:
    """The container's user is another one than ours."""
    for path in (bundle, *bundle.rglob("*")):
        mode = path.stat().st_mode & 0o777
        if path.is_dir():
            # A copy of a closed folder could not be removed again.
            path.chmod(mode | 0o755)
        else:
            path.chmod(mode | (0o555 if mode & 0o100 else 0o444))
