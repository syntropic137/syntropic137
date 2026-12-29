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
class Cost:
    """The most tokens a request can cost, as far as that can be told without its tokenizer."""

    input: int
    output: int

    @property
    def total(self) -> int:
        return self.input + self.output


@dataclass(frozen=True)
class Provider:
    host: str
    # Path and query, exactly.
    targets: frozenset[str]
    # Path, body, the body's size in bytes, and the models of the trial. Refuses or says the cost.
    check: Callable[[str, JsonObject, int, frozenset[str]], Cost]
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


# A token is at least one byte of the request, except for these. A small file can hold a large
# picture or many pages. A document can fill the whole context.
_ATTACHMENT_TOKENS = {"image": 10_000, "document": 1_000_000}
# What the provider adds for tools.
_ADDED_TOKENS = 5_000


def _check_blocks(content: JsonValue) -> int:
    """How many tokens its attachments can have.

    Does not look into a ``tool_use``: its input is the tool's own and can look like anything.
    """
    if isinstance(content, str) or content is None:
        return 0
    if not isinstance(content, list):
        raise RefusedError("the request has content of an unknown form")
    return sum(_check_block(as_object(item)) for item in content)


def _check_block(block: JsonObject) -> int:
    kind = as_text(block.get("type"))
    if kind not in _CLAUDE_BLOCKS:
        raise RefusedError(f"content of type {kind[:40]!r} is not allowed")
    attached = _ATTACHMENT_TOKENS.get(kind, 0)
    if "source" in block:
        source = as_object(block["source"])
        if as_text(source.get("type")) not in _CLAUDE_SOURCES:
            raise RefusedError("content has to be in the request, not behind a link")
        if source["type"] == "content":
            attached += _check_blocks(source.get("content"))
    if kind == "tool_result":
        attached += _check_blocks(block.get("content"))
    return attached


def _check_tools(tools: JsonValue) -> None:
    if not isinstance(tools, list):
        raise RefusedError("the tools are not a list")
    for tool in map(as_object, tools):
        # Every tool with another type runs at the provider, or could.
        if tool.get("type", "custom") != "custom":
            raise RefusedError(f"the tool type {as_text(tool.get('type'))[:40]!r} is not allowed")


def _check_context(settings: JsonValue) -> None:
    """Clearing is free. A summary is a call of its own, and the usage does not count it."""
    edits = as_object(settings).get("edits", [])
    kinds = [as_text(as_object(e).get("type")) for e in edits] if isinstance(edits, list) else [""]
    if not all(kind.startswith("clear_") for kind in kinds):
        raise RefusedError("only edits that clear the context are allowed")


def _check_claude(path: str, body: JsonObject, size: int, models: frozenset[str]) -> Cost:
    if unknown := sorted(set(body) - _CLAUDE_FIELDS):
        raise RefusedError(f"the field {unknown[0][:40]!r} is not allowed")
    if as_text(body.get("model")) not in models:
        raise RefusedError("this trial is for another model")
    _check_tools(body.get("tools", []))
    messages = body.get("messages")
    if not isinstance(messages, list):
        raise RefusedError("the messages are not a list")
    _check_context(body.get("context_management"))
    attached = _check_blocks(body.get("system"))
    attached += sum(_check_blocks(m.get("content")) for m in map(as_object, messages))
    if "/count_tokens" in path:
        return Cost(0, 0)
    most = body.get("max_tokens")
    if not isinstance(most, int) or isinstance(most, bool) or most < 1:
        raise RefusedError("max_tokens is not a number")
    return Cost(size + attached + _ADDED_TOKENS, most)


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

_INPUT = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_COUNTED = (*_INPUT, "output_tokens")
_MAX_LINE = 4 * 1024 * 1024


@dataclass
class Spending:
    """Reads the usage from an answer while it passes, streamed or not.

    What an answer did not say counts as the most it can be.
    """

    most: Cost
    # Nothing was sent yet, or the provider said no. Both are free.
    is_free: bool = True
    # 0 until there is an answer.
    status: int = 0
    _seen: dict[str, int] = field(default_factory=dict)
    _line: bytes = b""
    _is_whole: bool = False

    def starts(self) -> None:
        self.is_free = False

    def answered(self, status: int) -> None:
        self.status = status
        self.is_free = 400 <= status < 500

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
        self._is_whole |= event.get("type") in ("message_stop", "message")
        for usage in (event.get("usage"), as_object(event.get("message")).get("usage")):
            for name, count in as_object(usage).items():
                if name in _COUNTED and isinstance(count, int) and not isinstance(count, bool):
                    self._seen[name] = max(count, self._seen.get(name, 0))

    def total(self) -> int:
        if self.is_free:
            return 0
        self._read(self._line)
        self._line = b""
        given = sum(self._seen.get(name, 0) for name in _INPUT)
        # The first event has the input already, but only a start of the output.
        written = self._seen.get("output_tokens") if self._is_whole else None
        return (given or self.most.input) + (self.most.output if written is None else written)
