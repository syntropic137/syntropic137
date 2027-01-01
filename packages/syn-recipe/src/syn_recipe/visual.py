"""``visual-check.yaml``: which changes can be seen, and how somebody gets to see them.

A recipe declares it and code reads it. The agent has no say in whether it applies (ADR-082, D8).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import AfterValidator, Field, StringConstraints, model_validator

from syn_recipe.http_manifest import HttpContract
from syn_recipe.manifest import FieldName, Slug, Strict, is_inside
from syn_recipe.runtime.hook_dispatch import path_matches

if TYPE_CHECKING:
    from collections.abc import Iterable

    from syn_recipe.manifest import ToolContract

FILE = "visual-check.yaml"
MOST_CRITERIA = 20
# What the broker fills in for a tool that shows a commit.
_FILLED_IN = frozenset({"repo", "sha"})


def _relative(pattern: str) -> str:
    if not is_inside(pattern):
        msg = f"{pattern!r} has to be relative to the project, without empty, . or .. parts"
        raise ValueError(msg)
    return pattern


Glob = Annotated[str, AfterValidator(_relative)]
# One thing that can be answered with yes or no by looking.
Criterion = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500, pattern=r"^\P{C}+$")
]


class Capture(Strict):
    """The operation that shows a commit. Its contract is the recipe's, like that of any tool."""

    tool: Slug
    operation: Slug
    # The one input that the broker does not fill in. It takes the name of a surface.
    input: FieldName


class Surface(Strict):
    """Something that can be looked at, for example a site, and the files that it is made of."""

    name: Slug
    paths: Annotated[tuple[Glob, ...], Field(min_length=1)]
    # What has to be true after every change. The task adds its own.
    criteria: Annotated[tuple[Criterion, ...], Field(max_length=MOST_CRITERIA)] = ()

    def is_made_of(self, path: str) -> bool:
        return any(path_matches(pattern, path) for pattern in self.paths)


@dataclass(frozen=True)
class Changed:
    """The changed files that matter to the check. The others are declared as not visible."""

    visible: list[str]
    # On no list. Nobody has said whether they can be seen, and that is never a no.
    unclassified: list[str]


class VisualCheck(Strict):
    schema_: Literal["syn137.visual-check/v1"] = Field(alias="schema")
    capture: Capture
    surfaces: Annotated[tuple[Surface, ...], Field(min_length=1)]
    # Kinds of files that can be seen wherever they are. If no surface has such a file, then nobody
    # knows how to look at it, and that is no reason to say that all is well.
    visible: tuple[Glob, ...] = ()
    # What surely cannot be seen. A file that is also in one of the lists above can be seen.
    not_visible: tuple[Glob, ...] = ()

    @model_validator(mode="after")
    def _names_are_unique(self) -> Self:
        names = [surface.name for surface in self.surfaces]
        if len(names) != len(set(names)):
            msg = "surface names must be unique"
            raise ValueError(msg)
        return self

    def sort_out(self, paths: Iterable[str]) -> Changed:
        changed = Changed([], [])
        for path in paths:
            if self.has_surface(path) or any(path_matches(p, path) for p in self.visible):
                changed.visible.append(path)
            elif not any(path_matches(p, path) for p in self.not_visible):
                changed.unclassified.append(path)
        return changed

    def has_surface(self, path: str) -> bool:
        return any(surface.is_made_of(path) for surface in self.surfaces)

    def misfit(self, contract: ToolContract | HttpContract | None) -> str:
        """Why its tool cannot show the surfaces, or nothing if it can."""
        if isinstance(contract, HttpContract):
            return f"{self.capture.tool} has protocol: http, and only a program returns files"
        operations = contract.operations if contract else ()
        operation = next((o for o in operations if o.name == self.capture.operation), None)
        if operation is None:
            return f"{self.capture.tool} has no operation {self.capture.operation}"
        if not operation.returns_files:
            return f"{self.capture.operation} does not say returns_files: true"
        if {*operation.input.properties} != {*_FILLED_IN, self.capture.input}:
            return f"{self.capture.operation} has to take repo, sha and {self.capture.input}"
        takes = operation.input.properties[self.capture.input]
        unknown = [s.name for s in self.surfaces if not takes.accepts(s.name)]
        return f"{self.capture.operation} does not accept {unknown[0]}" if unknown else ""
