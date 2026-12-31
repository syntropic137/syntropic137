"""The ``agy --output-format stream-json`` stream shape, typed.

``agy`` is the Antigravity CLI. Each stdout line is an object whose ``event``
names it, with the payload under a key of the same name::

    {"event": "init", "init": {"model": ..., "cwd": ..., "tools": [...]}}
    {"event": "step_update", "step_update": {"step_index": 2, "state": ...}}
    {"event": "result", "result": {"status": "SUCCESS", "usage": {...}}}

Documented at https://antigravity.google/docs/cli/headless. The values below
marked "recorded" were read off real runs on 2026-12-28 and are not in that page.
"""

from __future__ import annotations

import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AntigravityEvent(StrEnum):
    """A line's ``event`` value, which is also the key of its payload."""

    INIT = "init"
    STEP_UPDATE = "step_update"
    RESULT = "result"


class AntigravityStepType(StrEnum):
    """A ``step_update``'s ``step_type`` (recorded)."""

    USER_INPUT = "user_input"
    AGENT_RESPONSE = "agent_response"
    TOOL = "tool"


class AntigravityStepState(StrEnum):
    """A ``step_update``'s ``state``. ``ERROR`` is recorded, not documented."""

    ACTIVE = "ACTIVE"
    DONE = "DONE"
    ERROR = "ERROR"


ANTIGRAVITY_STATUS_SUCCESS = "SUCCESS"
"""The one ``result.status`` that is not a failure. Any other value, a future
one included, means the run did not succeed."""

ANTIGRAVITY_COMMAND_TOOL = "run_command"

ANTIGRAVITY_TOOL_NAMES: dict[str, str] = {
    ANTIGRAVITY_COMMAND_TOOL: "Bash",
    "read_file": "Read",
    "write_file": "Write",
    "edit_file": "Edit",
}
"""Recorded stream tool names -> the names the timeline uses for every harness.

These are the names in ``step_update``, which are NOT those ``init.tools``
lists (``view_file``, ``write_to_file``, ...). A name that is not here keeps its
own spelling, so the platform treats it as a tool that may have done anything.
"""


class _Payload(BaseModel):
    """Read-only. Fields the platform does not use are dropped."""

    model_config = ConfigDict(frozen=True, extra="ignore")


class AntigravityUsage(_Payload):
    """``input_tokens`` excludes cached reads; ``output_tokens`` includes thinking."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0

    def plus(self, other: AntigravityUsage) -> AntigravityUsage:
        return AntigravityUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            cache_read_tokens=self.cache_read_tokens + other.cache_read_tokens,
        )

    def beyond(self, other: AntigravityUsage) -> AntigravityUsage:
        """What this counts that ``other`` does not, never below zero."""
        return AntigravityUsage(
            input_tokens=max(0, self.input_tokens - other.input_tokens),
            output_tokens=max(0, self.output_tokens - other.output_tokens),
            cache_read_tokens=max(0, self.cache_read_tokens - other.cache_read_tokens),
        )


class AntigravityToolParameters(_Payload):
    """The two parameters the platform reads. The others stay for the preview."""

    model_config = ConfigDict(extra="allow")

    command: str | None = Field(default=None, alias="CommandLine")
    path: str | None = Field(default=None, alias="Path")


class AntigravityToolError(_Payload):
    message: str | None = None


class AntigravityToolInfo(_Payload):
    parameters: AntigravityToolParameters | None = None
    output: str | None = None
    error: AntigravityToolError | None = None


class AntigravityStep(_Payload):
    conversation_id: str | None = None
    step_index: int | None = None
    state: str | None = None
    step_type: str | None = None
    tool_name: str | None = None
    text_delta: str | None = None
    usage: AntigravityUsage | None = None
    tool_info: AntigravityToolInfo | None = None


class AntigravityInit(_Payload):
    model: str | None = None


class AntigravityResult(_Payload):
    status: str | None = None
    response: str | None = None
    error: str | None = None
    num_turns: int | None = None
    duration_seconds: float | None = None
    usage: AntigravityUsage | None = None


class AntigravityLine(_Payload):
    """One stdout line. Only the payload its ``event`` names is set."""

    event: str
    conversation_id: str | None = None
    init: AntigravityInit | None = None
    step_update: AntigravityStep | None = None
    result: AntigravityResult | None = None

    @model_validator(mode="before")
    @classmethod
    def _refuse_a_payload_the_event_does_not_name(cls, line: object) -> object:
        """Which of the two is right, the name or the payload, cannot be known."""
        if isinstance(line, dict):
            for key in AntigravityEvent:
                if key in line and key != line.get("event"):
                    raise ValueError(f"a {key!r} payload under event {line.get('event')!r}")
        return line


def _no_key_twice(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """JSON lets the last of two equal keys win, which would lose what the first said."""
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("a key is there twice")
    return fields


def _no_such_number(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def load_antigravity_json(line: str) -> object:
    """The JSON on ``line``. ValueError if it is not JSON, or an object names a key twice."""
    return json.loads(line, object_pairs_hook=_no_key_twice, parse_constant=_no_such_number)


def may_be_antigravity_event(line: str) -> bool:
    """Whether ``line`` is not plain text: an object, or an event with something before it."""
    return line.lstrip().startswith("{") or '"event"' in line


def parse_antigravity_line(line: str) -> AntigravityLine | None:
    """The event on ``line``, or None: stdout also carries text that is not one."""
    if not line.lstrip().startswith("{"):
        return None
    try:
        return AntigravityLine.model_validate(load_antigravity_json(line))
    except ValueError:
        return None
