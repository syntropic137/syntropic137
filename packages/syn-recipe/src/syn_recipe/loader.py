"""Read a recipe directory's hooks and tools, and check that they fit together."""

from __future__ import annotations

import re
from collections.abc import Hashable
from dataclasses import dataclass
from typing import TYPE_CHECKING

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from syn_recipe import visual
from syn_recipe.http_manifest import HttpToolManifest
from syn_recipe.manifest import HookManifest, ToolManifest
from syn_recipe.visual import VisualCheck

if TYPE_CHECKING:
    from pathlib import Path


class RecipeError(ValueError):
    """The recipe is wrong. The message names the file and what to change."""


@dataclass(frozen=True)
class Tool:
    ref: str
    directory: Path
    manifest: ToolManifest | HttpToolManifest

    @property
    def has_its_own_program(self) -> bool:
        """Whether it starts a file of its own folder, and nothing from PATH."""
        return isinstance(self.manifest, ToolManifest) and self.manifest.command.startswith("./")


@dataclass(frozen=True)
class RecipeExtensions:
    """The parts of a recipe this package owns. The upstream loader owns the rest."""

    root: Path
    hooks: HookManifest | None
    tools: tuple[Tool, ...]
    # Which changes somebody has to look at. None if the recipe does not say.
    visual: VisualCheck | None = None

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


# What a plain text is by the Core Schema of YAML 1.2. Its numbers
# with a zero in front are missing here, see below.
_PLAIN = {
    "null": re.compile(r"null|Null|NULL|~|"),
    "bool": re.compile(r"true|True|TRUE|false|False|FALSE"),
    "int": re.compile(r"[-+]?(0|[1-9][0-9]{0,999})|0o[0-7]{1,999}|0x[0-9a-fA-F]{1,999}"),
    "float": re.compile(r"[-+]?(\.[0-9]+|(0|[1-9][0-9]*)(\.[0-9]*)?)([eE][-+]?[0-9]+)?"),
}
# What an author must not write without quotes, says the standard: some readers of 1.2 take it for
# a number and others for text.
_NOT_PLAIN = re.compile(
    r"[-+]?(\.inf|0b[01]+|0o[0-7]+|0x[0-9a-f]+|(\.[0-9]+|[0-9]+(\.[0-9]*)?)(e[-+]?[0-9]+)?)|\.nan",
    re.IGNORECASE,
)


class _HttpToolLoader(_UniqueKeyLoader):
    """As the standard reads a tool with ``protocol: http``: by YAML 1.2, and PyYAML knows 1.1.

    So ``on`` and ``1:30`` are text. A number that two readers of 1.2 may not read the same way,
    such as ``012``, is refused: one file must never be two different requests.
    """

    def resolve(self, kind: type[yaml.Node], value: str, implicit: object) -> str:
        if kind is not yaml.ScalarNode:
            return super().resolve(kind, value, implicit)  # type: ignore[no-any-return]
        is_plain = isinstance(implicit, tuple) and implicit[0]
        if is_plain:
            for name, looks in _PLAIN.items():
                if looks.fullmatch(value):
                    return f"tag:yaml.org,2002:{name}"
            if _NOT_PLAIN.fullmatch(value):
                msg = f"{value} is not the same for every reader: write it in quotes, or as a plain number"
                raise yaml.YAMLError(msg)
        return "tag:yaml.org,2002:str"

    def compose_node(self, parent: yaml.Node | None, index: int) -> yaml.Node | None:
        event = self.peek_event()
        if getattr(event, "tag", None) is not None:
            msg = f"a tag such as !!str is not allowed, on line {event.start_mark.line + 1}"
            raise yaml.YAMLError(msg)
        return super().compose_node(parent, index)


def _is_http(path: Path) -> bool:
    """Only which of the two manifests the file has to be. Whoever reads it says what is wrong."""
    try:
        root = yaml.compose(path.read_text(), Loader=yaml.SafeLoader)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    pairs = root.value if isinstance(root, yaml.MappingNode) else []
    return any(key.value == "protocol" and value.value == "http" for key, value in pairs)


def read_yaml[M: BaseModel](
    path: Path, model: type[M], loader: type[yaml.SafeLoader] = _UniqueKeyLoader
) -> M:
    try:
        return model.model_validate(
            yaml.load(path.read_text(), Loader=loader)
        )  # SafeLoader subclass
    except (OSError, UnicodeDecodeError, yaml.YAMLError, ValidationError) as err:
        msg = f"{path}: {err}"
        raise RecipeError(msg) from err


def _names_a_program(command: str) -> bool:
    """A name on PATH, an absolute path, or ./file inside the tool's own directory.

    Anything else could also mean a file in the workspace, where an agent can write. That
    includes a backslash and C:run, on Windows.
    """
    if "\\" in command:
        return False
    if command.startswith("./"):
        return command != "./" and ".." not in command.split("/")
    return command.startswith("/") or not (command.startswith(".") or set(command) & {"/", ":"})


def load_tool(directory: Path) -> Tool:
    """One tool: a folder that holds ``tool.yaml`` and all it needs."""
    links = [p for p in directory.rglob("*") if p.is_symlink()]
    if directory.is_symlink() or links:
        msg = f"{directory}: a tool may not contain symlinks, they would escape the bundle digest"
        raise RecipeError(msg)
    if not directory.is_dir():
        msg = f"{directory}: everything in tools/ has to be a folder with a tool.yaml"
        raise RecipeError(msg)
    file = directory / "tool.yaml"
    if _is_http(file):
        about = read_yaml(file, HttpToolManifest, _HttpToolLoader)
        return Tool(directory.name, directory, about)
    manifest = read_yaml(file, ToolManifest)
    if not _names_a_program(manifest.command):
        msg = (
            f"{directory}/tool.yaml: command {manifest.command} has to be a program name, an "
            "absolute path, or ./file for a file in this tool"
        )
        raise RecipeError(msg)
    if manifest.command.startswith("./") and not (directory / manifest.command).is_file():
        msg = f"{directory}/tool.yaml: command {manifest.command} is not a file in this tool"
        raise RecipeError(msg)
    return Tool(ref=directory.name, directory=directory, manifest=manifest)


def _read_hooks(folder: Path) -> HookManifest | None:
    """Hooks somebody wrote and nothing loads are the failure hooks exist to prevent."""
    # Not only exists(): it follows links, and a dangling one is an entry too.
    if not folder.exists() and not folder.is_symlink():
        return None
    names = {p.name for p in folder.iterdir()} if folder.is_dir() else set[str]()
    if names != {"hooks.yaml"}:
        found = ", ".join(sorted(names)) or "nothing"
        msg = f"{folder}: has to hold hooks.yaml and nothing else, and holds {found}"
        raise RecipeError(msg)
    return read_yaml(folder / "hooks.yaml", HookManifest)


def _first_part(path: str) -> str:
    """The first real part of a path, by the rule the standard's own loader uses."""
    return next((part for part in path.split("/") if part not in ("", ".")), "")


def _is_hooks(part: str) -> bool:
    """ASCII letter case only, as in the standard: a Kelvin sign is not a ``k``."""
    return part.isascii() and part.lower() == "hooks"


def _read_visual(
    root: Path, extra_paths: tuple[str, ...], tools: tuple[Tool, ...]
) -> VisualCheck | None:
    """A recipe that lost this file, or that forgot to declare it, may not run without the check."""
    file = root / visual.FILE
    is_there = file.exists() or file.is_symlink()
    if is_there != (visual.FILE in extra_paths):
        msg = f"{root}: {visual.FILE} has to be there and in extra_paths of recipe.yaml, or neither"
        raise RecipeError(msg)
    if not is_there:
        return None
    check = read_yaml(file, VisualCheck)
    tool = next((tool for tool in tools if tool.ref == check.capture.tool), None)
    if problem := check.misfit(tool.manifest.contract if tool else None):
        msg = f"{file}: {problem}"
        raise RecipeError(msg)
    return check


def load_recipe(root: Path) -> RecipeExtensions:
    # Absolute, because tools are later started from inside the agent's workspace.
    root = root.resolve()
    tools_dir, hooks_file = root / "tools", root / "hooks" / "hooks.yaml"
    recipe = read_yaml(root / "recipe.yaml", _RecipeRoot)
    if any(_is_hooks(_first_part(p)) for p in recipe.extra_paths):
        msg = (
            f"{root}/recipe.yaml: extra_paths may not name hooks; an older loader would ignore them"
        )
        raise RecipeError(msg)
    if tools_dir.is_symlink():
        msg = f"{tools_dir}: may not be a symlink, its target is not part of the recipe"
        raise RecipeError(msg)
    tools = tuple(load_tool(d) for d in sorted(tools_dir.iterdir())) if tools_dir.is_dir() else ()
    hooks = _read_hooks(hooks_file.parent)
    recipe_extensions = RecipeExtensions(
        root=root,
        hooks=hooks,
        tools=tools,
        visual=_read_visual(root, recipe.extra_paths, tools),
    )
    for hook in hooks.hooks if hooks else ():
        if recipe_extensions.tool(hook.run.tool).manifest.protocol != "subprocess":
            msg = (
                f"{hooks_file}: hook {hook.id} runs {hook.run.tool}, which is not a subprocess tool"
            )
            raise RecipeError(msg)
    return recipe_extensions
