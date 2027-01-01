"""What an input of an HTTP operation may be. The rules for a program's arguments do not hold here.

A value is a JSON value of the input's own type, and nothing is converted: the text "5" is no
integer. ``accepts`` says if it is one. ``as_text`` is how it is written in a path or a query, and
``as_json`` in a body.
"""

from __future__ import annotations

import re
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, JsonValue, StrictBool, field_validator, model_validator

from syn_recipe.manifest import FieldName, Strict, ToolInput

# What every JSON implementation reads as the same number.
LARGEST = 2**53 - 1
# Of free text, in code points, and the most bytes that JSON makes of one: two escaped halves.
LONGEST_TEXT = 100_000
ESCAPED_BYTES = 12
_Whole = Annotated[int, Field(strict=True, ge=-LARGEST, le=LARGEST)]
_CONTROL = re.compile("[\x00-\x1f\x7f]")
# Of a surrogate pair. It cannot be written as UTF-8.
HALF = re.compile("[\ud800-\udfff]")
_NOT_IN_A_PATH = frozenset("/\\%")


def fits_in_a_path(value: str) -> bool:
    """A server may decode a path before it splits it, so encoding alone is not enough."""
    return value not in ("", ".", "..") and not _NOT_IN_A_PATH & set(value)


def refuse_null(data: object) -> object:
    """A field that is there and empty is a mistake, and not the same as no field."""
    if isinstance(data, dict):
        for name, value in data.items():
            if value is None:
                msg = f"{name} is null: leave it out"
                raise ValueError(msg)
    return data


def is_text(value: str, but: str = "") -> bool:
    """Not empty, no control character ``but`` these, and no half of a character."""
    return bool(value) and not (
        any(c not in but for c in _CONTROL.findall(value)) or HALF.search(value)
    )


class _Input(Strict):
    def as_json(self, value: JsonValue) -> JsonValue:
        return value

    @model_validator(mode="before")
    @classmethod
    def _says_no_null(cls, data: object) -> object:
        return refuse_null(data)


class HttpString(_Input):
    """Text of a known form, or free text up to a length. A leading ``-`` is only a character."""

    type: Literal["string"]
    pattern: str | None = None
    enum: tuple[str, ...] | None = None
    # In code points.
    max_length: Annotated[int, Field(strict=True, ge=1, le=LONGEST_TEXT)] | None = None
    description: str = ""

    @property
    def most_bytes(self) -> int:
        """Of free text in a request to the broker, and on record."""
        return ESCAPED_BYTES * (self.max_length or 0)

    @model_validator(mode="after")
    def _is_bounded(self) -> Self:
        if [self.pattern, self.enum, self.max_length].count(None) != 2:
            msg = "a string input needs exactly one of pattern, enum or max_length"
            raise ValueError(msg)
        if self.pattern is not None:
            # The same patterns as for a program.
            ToolInput(type="string", pattern=self.pattern)
        if self.enum is not None and not all(map(is_text, self.enum or ("",))):
            msg = "enum values must exist, and may not be empty or hold control characters"
            raise ValueError(msg)
        return self

    def accepts(self, value: JsonValue) -> bool:
        if not isinstance(value, str):
            return False
        if self.max_length is not None:
            return len(value) <= self.max_length and is_text(value, but="\n\t")
        if not is_text(value):
            return False
        if self.enum is not None:
            return value in self.enum
        return self.pattern is not None and re.fullmatch(self.pattern, value) is not None

    def as_text(self, value: JsonValue) -> str:
        return str(value)


class HttpInteger(_Input):
    most_bytes: ClassVar[int] = 0
    type: Literal["integer"]
    minimum: _Whole
    maximum: _Whole
    description: str = ""

    @model_validator(mode="after")
    def _has_a_value(self) -> Self:
        if self.minimum > self.maximum:
            msg = "minimum is larger than maximum"
            raise ValueError(msg)
        return self

    def accepts(self, value: JsonValue) -> bool:
        # For Python, True is an int. In JSON, 5.0 is the same number as 5, and what counts is the
        # binary64 value, which is what Python has read.
        if not isinstance(value, int | float) or isinstance(value, bool):
            return False
        return value == value // 1 and self.minimum <= value <= self.maximum

    def as_json(self, value: JsonValue) -> JsonValue:
        return int(value) if isinstance(value, float) else value

    def as_text(self, value: JsonValue) -> str:
        return str(self.as_json(value))


class HttpBoolean(_Input):
    most_bytes: ClassVar[int] = 0
    type: Literal["boolean"]
    description: str = ""

    def accepts(self, value: JsonValue) -> bool:
        return isinstance(value, bool)

    def as_text(self, value: JsonValue) -> str:
        return "true" if value else "false"


HttpInput = Annotated[HttpString | HttpInteger | HttpBoolean, Field(discriminator="type")]


class HttpOperationInput(Strict):
    """As for a program, and an operation may also take nothing."""

    type: Literal["object"]
    additionalProperties: StrictBool  # JSON Schema's own spelling
    required: tuple[FieldName, ...]
    properties: dict[FieldName, HttpInput]

    @field_validator("additionalProperties")
    @classmethod
    def _is_closed(cls, value: bool) -> bool:
        if value:
            msg = "has to be false"
            raise ValueError(msg)
        return value
