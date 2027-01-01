"""A tool that is only a description: ``protocol: http`` in ``tools/<ref>/tool.yaml`` (ADR-082).

It starts no program. Each operation is one request, and the broker of a job sends it. A contract
can write neither a host nor a header: the connector that ``credential.ref`` names has both.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Annotated, Literal, Self

from pydantic import (
    Field,
    JsonValue,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from syn_recipe.http_inputs import (
    HALF,
    LARGEST,
    HttpBoolean,
    HttpOperationInput,
    HttpString,
    fits_in_a_path,
    is_text,
    refuse_null,
)
from syn_recipe.manifest import (
    Credential,
    Effects,
    ExitClass,
    Implementation,
    Retry,
    SemVer,
    Slug,
    Strict,
)

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from syn_recipe.http_inputs import HttpInput

_FIELD = re.compile(r"\{([a-z][a-z0-9_]*)\}")
# What a path may say as it stands. No percent sign: it is written plainly, and encoded once.
PLAIN_IN_PATH = "-._~!$&'()*+,;=:@"
_PLAIN_SEGMENT = re.compile(rf"[A-Za-z0-9{re.escape(PLAIN_IN_PATH)}]+")
# How many objects and arrays can be in each other in a body, with the body itself.
_DEEPEST = 8


def input_in(text: str) -> str | None:
    """The input that takes the place of ``text``, or None if the text is meant as it stands."""
    match = _FIELD.fullmatch(text)
    return match[1] if match else None


def _check_whole(text: str) -> str:
    # No brace at all in a text that is meant as it stands: it could be a misspelled input.
    if ("{" in text or "}" in text) and input_in(text) is None:
        msg = f"{text!r}: an input fills a whole segment, value or string, never a part of one"
        raise ValueError(msg)
    if HALF.search(text):
        msg = f"{text!r} has half of a character, which nothing can send"
        raise ValueError(msg)
    return text


def _check_name(name: str) -> None:
    """Of a parameter or a member. An input cannot choose one."""
    if not is_text(name) or "{" in name or "}" in name:
        msg = f"{name!r} cannot be a name: it is empty, or has a brace or a control character"
        raise ValueError(msg)


def _strings(value: JsonValue) -> Iterator[str]:
    """Every string that can be an input. A name cannot."""
    return (plain for plain in _plain_values(value) if isinstance(plain, str))


def _plain_values(value: JsonValue, depth: int = 0) -> Iterator[str | int | float | None]:
    if not isinstance(value, list | dict):
        yield value
        return
    if depth == _DEEPEST:
        msg = f"json is more than {_DEEPEST} levels deep"
        raise ValueError(msg)
    for item in value.values() if isinstance(value, dict) else value:
        yield from _plain_values(item, depth + 1)


def _names(value: JsonValue) -> Iterator[str]:
    """Every name of a member. ``_plain_values`` has seen how deep it is."""
    if isinstance(value, dict):
        yield from value
    if isinstance(value, list | dict):
        for item in value.values() if isinstance(value, dict) else value:
            yield from _names(item)


class HttpRequest(Strict):
    """One request. Any text that is exactly ``{name}`` is an input, encoded for where it is."""

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str
    query: dict[str, str] = Field(default_factory=dict)
    json_: dict[str, JsonValue] | None = Field(default=None, alias="json")

    @model_validator(mode="before")
    @classmethod
    def _says_no_null(cls, data: object) -> object:
        # Only in the body itself is null a value.
        return refuse_null(data)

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
        for name, value in query.items():
            _check_name(name)
            _check_whole(value)
        return query

    @model_validator(mode="after")
    def _has_a_body_that_can_be_sent(self) -> Self:
        if self.json_ is None:
            return self
        if self.method in ("GET", "DELETE"):
            msg = f"a {self.method} has no json"
            raise ValueError(msg)
        for text in _strings(self.json_):
            _check_whole(text)
        for name in _names(self.json_):
            _check_name(name)
        if any(isinstance(n, int) and abs(n) > LARGEST for n in _plain_values(self.json_)):
            msg = f"json has a whole number beyond {LARGEST}: not every reader keeps it as it is"
            raise ValueError(msg)
        # NaN is a number for YAML and none for JSON.
        json.dumps(self.json_, allow_nan=False)
        return self

    @property
    def segments(self) -> tuple[str, ...]:
        return tuple(self.path.split("/")[1:])

    @property
    def inputs(self) -> set[str]:
        texts = (*self.segments, *self.query.values(), *_strings(self.json_))
        return {name for text in texts if (name := input_in(text)) is not None}


def _misplaced(kind: HttpInput, *, is_in_path: bool, is_in_query: bool) -> str:
    """Why an input cannot be where it is used, or nothing."""
    if isinstance(kind, HttpBoolean) and is_in_path:
        return "a boolean cannot be a part of a path"
    if not isinstance(kind, HttpString):
        return ""
    if kind.max_length is not None and (is_in_path or is_in_query):
        return "with max_length it can only be used in json"
    if is_in_path and not all(map(fits_in_a_path, kind.enum or ())):
        return "its enum has a value that cannot be a part of a path"
    return ""


class HttpOperation(Strict):
    name: Slug
    description: str = ""
    http: HttpRequest
    input: HttpOperationInput
    effects: Effects
    # The standard lets a contract say false, which changes nothing.
    returns_files: StrictBool = False

    @field_validator("returns_files")
    @classmethod
    def _returns_no_files(cls, value: bool) -> bool:
        if value:
            msg = "only a program returns files: the answer of protocol http is one JSON value"
            raise ValueError(msg)
        return value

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

    @property
    def free_texts(self) -> frozenset[str]:
        """The names of the inputs that take any text up to a length."""
        return frozenset(name for name, kind in self.input.properties.items() if kind.most_bytes)

    @property
    def most_text_bytes(self) -> int:
        """Of all its free text, however it is escaped."""
        return sum(kind.most_bytes for kind in self.input.properties.values())

    def misfit_in_path(self, inputs: Mapping[str, JsonValue]) -> str:
        """The name of an accepted input that still cannot be a part of the path, or nothing."""
        for name in filter(None, map(input_in, self.http.segments)):
            if not fits_in_a_path(self.input.properties[name].as_text(inputs[name])):
                return name
        return ""

    @model_validator(mode="after")
    def _inputs_fit_where_they_are_used(self) -> Self:
        in_path = {input_in(text) for text in self.http.segments}
        in_query = {input_in(text) for text in self.http.query.values()}
        for name, kind in self.input.properties.items():
            why = _misplaced(kind, is_in_path=name in in_path, is_in_query=name in in_query)
            if why:
                msg = f"operation {self.name}: input {name}: {why}"
                raise ValueError(msg)
        return self


class HttpStatus(Strict):
    """What an answer with this status means, if its body is one JSON value (none with a 204)."""

    status: Annotated[int, Field(strict=True, ge=200, le=599)]
    class_: ExitClass = Field(alias="class")
    retry: Retry
    meaning: str = ""


class HttpContract(Strict):
    id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")]
    version: SemVer
    implementation: Implementation
    # Not optional as for a program: it names the connector, and with it the host.
    credential: Credential
    timeout_s: Annotated[int, Field(strict=True, ge=1, le=14_400)]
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
