"""Which model calls a trial may make, for each provider.

A provider can look things up for the model on its own side, where a sandbox without a network does
not help. So a request may only hold what is known to stay between the agent and the model.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Never

from syn_recipe.runtime.hook_dispatch import as_object, as_text

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue


class RefusedError(Exception):
    """The text is for the agent, so it holds nothing of the host."""


@dataclass(frozen=True)
class Provider:
    host: str
    # Path and query, exactly.
    targets: frozenset[str]
    # Refuses, or returns the most tokens the answer can have.
    check: Callable[[JsonObject, frozenset[str]], int]
    login_header: Callable[[str], Mapping[str, str]]


def _once(pairs: list[tuple[str, JsonValue]]) -> JsonObject:
    found = dict(pairs)
    if len(found) != len(pairs):
        # The provider could read the other one.
        raise RefusedError("the request names something twice")
    return found


def _no_constant(name: str) -> Never:
    raise RefusedError(f"{name} is not JSON")


def read_body(raw: bytes) -> JsonObject:
    try:
        body = json.loads(raw.decode(), object_pairs_hook=_once, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        raise RefusedError("the request is not JSON") from None
    if not isinstance(body, dict):
        raise RefusedError("the request is not a JSON object")
    return body


# --- Claude ---------------------------------------------------------------------

_CLAUDE_FIELDS = frozenset(
    (
        *("model", "messages", "system", "tools", "tool_choice", "max_tokens", "stream"),
        *("thinking", "output_config", "metadata", "stop_sequences", "context_management"),
        *("temperature", "top_p", "top_k", "cache_control", "diagnostics"),
    )
)
# Text in the request itself. "url" and "file" make the provider fetch something.
_CLAUDE_SOURCES = frozenset(("base64", "text", "content"))
_CLAUDE_BLOCKS = frozenset(
    (
        *("text", "image", "document", "thinking", "redacted_thinking"),
        *("tool_use", "tool_result", "tool_reference", "compaction"),
    )
)


def _check_blocks(content: JsonValue) -> None:
    """Not what is inside a ``tool_use``: its input is the tool's own and can look like anything."""
    if isinstance(content, str) or content is None:
        return
    if not isinstance(content, list):
        raise RefusedError("the request has content of an unknown form")
    for item in content:
        block = as_object(item)
        kind = as_text(block.get("type"))
        if kind not in _CLAUDE_BLOCKS:
            raise RefusedError(f"content of type {kind[:40]!r} is not allowed")
        if "source" in block:
            source = as_object(block["source"])
            if source.get("type") not in _CLAUDE_SOURCES:
                raise RefusedError("content has to be in the request, not behind a link")
            if source["type"] == "content":
                _check_blocks(source.get("content"))
        if kind == "tool_result":
            _check_blocks(block.get("content"))


def _check_claude(body: JsonObject, models: frozenset[str]) -> int:
    if unknown := sorted(set(body) - _CLAUDE_FIELDS):
        raise RefusedError(f"the field {unknown[0][:40]!r} is not allowed")
    if body.get("model") not in models:
        raise RefusedError("this trial is for another model")
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise RefusedError("the tools are not a list")
    for tool in map(as_object, tools):
        # Every tool with another type runs at the provider, or could.
        if tool.get("type", "custom") != "custom":
            raise RefusedError(f"the tool type {as_text(tool.get('type'))[:40]!r} is not allowed")
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise RefusedError("the messages are not a list")
    _check_blocks(body.get("system"))
    for message in map(as_object, messages):
        _check_blocks(message.get("content"))
    most = body.get("max_tokens", 0)
    if not isinstance(most, int) or isinstance(most, bool) or most < 0:
        raise RefusedError("max_tokens is not a number")
    return most


CLAUDE = Provider(
    host="api.anthropic.com",
    targets=frozenset(
        f"/v1/messages{path}{query}"
        for path in ("", "/count_tokens")
        for query in ("", "?beta=true")
    ),
    check=_check_claude,
    login_header=lambda token: {"Authorization": f"Bearer {token}"},
)

# The other two follow once their real requests were recorded with a placeholder.
PROVIDERS: dict[str, Provider] = {"claude": CLAUDE}


# --- What it cost -----------------------------------------------------------------

_COUNTED = (
    "input_tokens",
    "output_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
)
_MAX_LINE = 4 * 1024 * 1024


@dataclass
class Spending:
    """Reads the usage from an answer while it passes, streamed or not."""

    # What an answer can have cost if it was cut off before it said so.
    most: int
    _seen: dict[str, int] = field(default_factory=dict)
    _line: bytes = b""
    _is_whole: bool = False

    def see(self, part: bytes) -> None:
        *lines, rest = (self._line + part).split(b"\n")
        for line in lines:
            self._read(line)
        self._line = rest if len(rest) <= _MAX_LINE else b""

    def _read(self, line: bytes) -> None:
        text = line.strip().removeprefix(b"data:").strip()
        if not text.startswith(b"{"):
            return
        try:
            event = as_object(json.loads(text))
        except (ValueError, RecursionError):
            return
        kind = event.get("type")
        self._is_whole |= kind in ("message_stop", "message") or (
            kind is None and "input_tokens" in event
        )
        for usage in (event.get("usage"), as_object(event.get("message")).get("usage")):
            for name, count in as_object(usage).items():
                if name in _COUNTED and isinstance(count, int) and not isinstance(count, bool):
                    self._seen[name] = max(count, self._seen.get(name, 0))

    def total(self) -> int:
        self._read(self._line)
        self._line = b""
        missing = 0 if self._is_whole else self.most
        return sum(self._seen.values()) + missing
