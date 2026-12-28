"""Shared identifiers for the ``agy --output-format stream-json`` stream shape.

``agy`` is the Antigravity CLI. Each stdout line is an object whose ``event``
names it, with the payload under a key of the same name::

    {"event": "init", "init": {"model": ..., "cwd": ..., "tools": [...]}}
    {"event": "step_update", "step_update": {"step_index": 2, "state": ...}}
    {"event": "result", "result": {"status": "SUCCESS", "usage": {...}}}

Documented at https://antigravity.google/docs/cli/headless. The values below
marked "recorded" were read off real runs on 2026-12-28 and are not in that page.
"""

from __future__ import annotations

from enum import StrEnum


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
