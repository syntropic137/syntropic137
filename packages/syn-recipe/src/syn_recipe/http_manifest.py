"""A tool that is only a description: ``protocol: http`` in ``tools/<ref>/tool.yaml`` (ADR-082).

It starts no program. Each operation is one request, and the broker of a job sends it. A contract
can write neither a host nor a header: the connector that ``credential.ref`` names has both.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import Field, JsonValue, StringConstraints, field_validator, model_validator

from syn_recipe.manifest import (
    Credential,
    Effects,
    ExitClass,
    Implementation,
    OperationInput,
    Retry,
    SemVer,
    Slug,
    Strict,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

_FIELD = re.compile(r"\{([a-z][a-z0-9_]*)\}")
# What a path may say as it stands. No percent sign: it is written plainly, and encoded once.
PLAIN_IN_PATH = "-._~!$&'()*+,=:@"
_PLAIN_SEGMENT = re.compile(rf"[A-Za-z0-9{re.escape(PLAIN_IN_PATH)}]+")
_QueryName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.\[\]-]*$")]


def input_in(text: str) -> str | None:
    """The input that takes the place of ``text``, or None if the text is meant as it stands."""
    match = _FIELD.fullmatch(text)
    return match[1] if match else None


def _check_whole(text: str) -> str:
    if _FIELD.search(text) and input_in(text) is None:
        msg = f"{text!r}: an input fills a whole segment, value or string, never a part of one"
        raise ValueError(msg)
    return text


def _strings(value: JsonValue) -> Iterator[str]:
    """Every string that can be an input. A key cannot."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            if _FIELD.search(key):
                msg = f"json key {key!r}: an input cannot choose a key"
                raise ValueError(msg)
            yield from _strings(item)


class HttpRequest(Strict):
    """One request. Any text that is exactly ``{name}`` is an input, encoded for where it is."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    query: dict[_QueryName, str] = Field(default_factory=dict)
    json_: dict[str, JsonValue] | None = Field(default=None, alias="json")

    @field_validator("path")
    @classmethod
    def _is_plain_path(cls, path: str) -> str:
        first, *segments = path.split("/")
        # One slash at the end is a different resource for some services.
        inner = segments[:-1] if segments and not segments[-1] else segments
        if first or not segments:
            msg = f"path {path!r} has to start with /"
            raise ValueError(msg)
        for segment in inner:
            is_plain = _PLAIN_SEGMENT.fullmatch(segment) and segment not in (".", "..")
            if not is_plain and input_in(_check_whole(segment)) is None:
                msg = f"path {path!r}: {segment!r} is neither a plain segment nor one input"
                raise ValueError(msg)
        return path

    @field_validator("query")
    @classmethod
    def _has_whole_values(cls, query: dict[str, str]) -> dict[str, str]:
        for value in query.values():
            _check_whole(value)
        return query

    @model_validator(mode="after")
    def _has_a_body_that_can_be_sent(self) -> Self:
        if self.json_ is None:
            return self
        if self.method == "GET":
            msg = "a GET has no json"
            raise ValueError(msg)
        # NaN is a number for YAML and none for JSON.
        json.dumps(self.json_, allow_nan=False)
        for text in _strings(self.json_):
            _check_whole(text)
        return self

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(self.path.split("/")[1:])

    @property
    def inputs(self) -> set[str]:
        texts = (*self.segments, *self.query.values(), *_strings(self.json_))
        return {name for text in texts if (name := input_in(text)) is not None}


class HttpOperation(Strict):
    name: Slug
    description: str = ""
    http: HttpRequest
    input: OperationInput
    effects: Effects

    @model_validator(mode="after")
    def _fits_together(self) -> Self:
        if not self.http.inputs == set(self.input.required) == set(self.input.properties):
            msg = (
                f"operation {self.name}: the inputs of http, required and properties must be the "
                "same set"
            )
            raise ValueError(msg)
        # The operator's yes to an operation depends on this word. A search can be a POST.
        if self.effects is Effects.READ_ONLY and self.http.method in ("PUT", "PATCH", "DELETE"):
            msg = f"operation {self.name}: a {self.http.method} is not read-only"
            raise ValueError(msg)
        return self


class HttpStatus(Strict):
    """What an answer with this status means, if it is also one JSON object."""

    status: Annotated[int, Field(ge=200, le=599)]
    class_: ExitClass = Field(alias="class")
    retry: Retry
    meaning: str = ""


class HttpContract(Strict):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")]
    version: SemVer
    implementation: Implementation
    # Not optional as for a program: it names the connector, and with it the host.
    credential: Credential
    timeout_s: Annotated[int, Field(ge=1, le=14_400)]
    operations: Annotated[tuple[HttpOperation, ...], Field(min_length=1)]
    statuses: Annotated[tuple[HttpStatus, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _names_are_unique(self) -> Self:
        for what, values in (
            ("operation name", [o.name for o in self.operations]),
            ("status", [s.status for s in self.statuses]),
        ):
            if len(values) != len(set(values)):
                msg = f"duplicate {what}"
                raise ValueError(msg)
        return self


class HttpToolManifest(Strict):
    """No ``command`` and no ``args``: nothing is started for it."""

    name: Annotated[str, StringConstraints(pattern=r"\S")]
    description: str = ""
    protocol: Literal["http"]
    contract: HttpContract
