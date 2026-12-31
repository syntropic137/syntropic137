"""What an input of an HTTP operation may be. The rules for a program's arguments do not hold here.

An agent's client sends every value as text. ``accepts`` says if the text is a value, and
``as_json`` is that value.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Annotated, ClassVar, Literal, Self

from pydantic import Field, JsonValue, model_validator

from syn_recipe.manifest import FieldName, Strict, ToolInput

# What every JSON implementation reads as the same number.
_LARGEST = 2**53 - 1
_Whole = Annotated[int, Field(strict=True, ge=-_LARGEST, le=_LARGEST)]
# One spelling for each number. At most 16 digits, so nobody makes a number of a megabyte.
_DECIMAL = re.compile(r"0|-?[1-9][0-9]{0,15}")
_NOT_IN_A_PATH = frozenset("/\\%")


def fits_in_a_path(value: str) -> bool:
    """A server may decode a path before it splits it, so encoding alone is not enough."""
    return value not in ("", ".", "..") and not _NOT_IN_A_PATH & set(value)


def is_text(value: str, but: str = "") -> bool:
    """Not empty, no control character ``but`` these, and no half of a character."""
    return value != "" and all(
        c in but or unicodedata.category(c) not in ("Cc", "Cs") for c in value
    )


class HttpString(Strict):
    """Text of a known form, or free text up to a length. A leading ``-`` is only a character."""

    type: Literal["string"]
    pattern: str | None = None
    enum: tuple[str, ...] | None = None
    # In code points.
    max_length: Annotated[int, Field(strict=True, ge=1, le=100_000)] | None = None
    description: str = ""

    @property
    def most_bytes(self) -> int:
        """Of free text in a request to the broker: twelve for what JSON escapes as two halves."""
        return 12 * (self.max_length or 0)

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

    def accepts(self, value: str) -> bool:
        if self.max_length is not None:
            return len(value) <= self.max_length and is_text(value, but="\n\t")
        if not is_text(value):
            return False
        if self.enum is not None:
            return value in self.enum
        return self.pattern is not None and re.fullmatch(self.pattern, value) is not None

    def as_json(self, value: str) -> JsonValue:
        return value


class HttpInteger(Strict):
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

    def accepts(self, value: str) -> bool:
        is_whole = _DECIMAL.fullmatch(value) is not None
        return is_whole and self.minimum <= int(value) <= self.maximum

    def as_json(self, value: str) -> JsonValue:
        return int(value)


class HttpBoolean(Strict):
    most_bytes: ClassVar[int] = 0
    type: Literal["boolean"]
    description: str = ""

    def accepts(self, value: str) -> bool:
        return value in ("true", "false")

    def as_json(self, value: str) -> JsonValue:
        return value == "true"


HttpInput = Annotated[HttpString | HttpInteger | HttpBoolean, Field(discriminator="type")]


class HttpOperationInput(Strict):
    """As for a program, and an operation may also take nothing."""

    type: Literal["object"]
    additionalProperties: Literal[False]  # JSON Schema's own spelling
    required: tuple[FieldName, ...]
    properties: dict[FieldName, HttpInput]
