"""Read a recipe directory's hooks and tools, and check that they fit together."""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from syn_recipe.manifest import HookManifest, ToolManifest

if TYPE_CHECKING:
    from pathlib import Path


class RecipeError(ValueError):
    """The recipe is wrong. The message names the file and what to change."""


@dataclass(frozen=True)
class Tool:
    ref: str
    directory: Path
    manifest: ToolManifest


@dataclass(frozen=True)
class RecipeExtensions:
    """The parts of a recipe this package owns. The upstream loader owns the rest."""

    root: Path
    hooks: HookManifest | None
    tools: tuple[Tool, ...]

    def tool(self, ref: str) -> Tool:
        for tool in self.tools:
            if tool.ref == ref:
                return tool
        msg = f"no tools/{ref}/tool.yaml in {self.root}"
        raise RecipeError(msg)


class _RecipeRoot(BaseModel):
    # Only what is needed to refuse hiding hooks; every other field is upstream's to judge.
    model_config = ConfigDict(frozen=True, extra="ignore")
    extra_paths: tuple[str, ...] = ()


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader keeps the LAST of two equal keys, so a second `on_failure: warn` would win."""

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Hashable, object]:
        seen: set[object] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)  # pyright: ignore[reportUnknownMemberType]
            # Not bytes: they would later be read as text, and replace the key they then equal.
            if not isinstance(key, Hashable) or isinstance(key, bytes):
                msg = f"a key has to be one plain value, on line {key_node.start_mark.line + 1}"
                raise yaml.YAMLError(msg)
            if key in seen:
                msg = f"duplicate key {key!r} on line {key_node.start_mark.line + 1}"
                raise yaml.YAMLError(msg)
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def read_yaml[M: BaseModel](path: Path, model: type[M]) -> M:
    try:
        return model.model_validate(
            yaml.load(path.read_text(), Loader=_UniqueKeyLoader)
        )  # SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as err:
        msg = f"{path}: {err}"
        raise RecipeError(msg) from err


def _load_tool(directory: Path) -> Tool:
    links = [p for p in directory.rglob("*") if p.is_symlink()]
    if directory.is_symlink() or links:
        msg = f"{directory}: a tool may not contain symlinks, they would escape the bundle digest"
        raise RecipeError(msg)
    manifest = read_yaml(directory / "tool.yaml", ToolManifest)
    if manifest.command.startswith("."):
        script = directory / manifest.command
        if not script.resolve().is_relative_to(directory.resolve()) or not script.is_file():
            msg = f"{directory}/tool.yaml: command {manifest.command} is not a file in this tool"
            raise RecipeError(msg)
    elif "/" in manifest.command and not manifest.command.startswith("/"):
        msg = f"{directory}/tool.yaml: start command {manifest.command} with ./ to mean this tool"
        raise RecipeError(msg)
    return Tool(ref=directory.name, directory=directory, manifest=manifest)


def load_recipe(root: Path) -> RecipeExtensions:
    # Absolute, because tools are later started from inside the agent's workspace.
    root = root.resolve()
    tools_dir, hooks_file = root / "tools", root / "hooks" / "hooks.yaml"
    recipe = read_yaml(root / "recipe.yaml", _RecipeRoot)
    if any(p.strip("./").split("/")[0] == "hooks" for p in recipe.extra_paths):
        msg = (
            f"{root}/recipe.yaml: extra_paths may not name hooks; an older loader would ignore them"
        )
        raise RecipeError(msg)
    tools = (
        tuple(_load_tool(d) for d in sorted(tools_dir.iterdir()) if d.is_dir() or d.is_symlink())
        if tools_dir.is_dir()
        else ()
    )
    hooks = read_yaml(hooks_file, HookManifest) if hooks_file.exists() else None
    recipe_extensions = RecipeExtensions(root=root, hooks=hooks, tools=tools)
    for hook in hooks.hooks if hooks else ():
        if recipe_extensions.tool(hook.run.tool).manifest.protocol != "subprocess":
            msg = (
                f"{hooks_file}: hook {hook.id} runs {hook.run.tool}, which is not a subprocess tool"
            )
            raise RecipeError(msg)
    return recipe_extensions
