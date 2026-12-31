"""What ``codex exec --json`` prints, and what Codex writes down about a session.

One JSON object in each line. The names are from Codex's own source, tag rust-v0.179.0:
``exec/src/exec_events.rs`` for what it prints, ``protocol/src/protocol.rs`` for what it keeps.
All of it is text from outside, so both a line and the whole have a largest size.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING

from syn_recipe.evals.counts import count
from syn_recipe.runtime.hook_dispatch import HookFailure, as_object, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from pathlib import Path

    from syn_recipe.runtime.hook_dispatch import JsonObject

_LONGEST_LINE = 8 * 1024 * 1024
# Of what one session may print, and of all that Codex keeps about it.
MOST_BYTES = 512 * 1024 * 1024
_LONGEST_NAME = 200
# As exec/src/event_processor_with_jsonl_output.rs writes it, when the provider names another model
# than the one that was asked for.
_REROUTED = re.compile(r"model rerouted: .* -> (\S+) \(")
# What a session holds that only says something. Every other kind of item is something it did.
_TALK = ("agent_message", "reasoning", "error")


class TooLargeError(ValueError):
    """Nobody reads the rest, so nothing may be concluded from the beginning."""


@dataclass
class Tokens:
    """As Codex counts: the input includes what came from a cache or was written to one."""

    input: int = 0
    cached: int = 0
    cache_write: int = 0
    output: int = 0

    @classmethod
    def of(cls, said: JsonObject) -> Tokens:
        return cls(
            count(said.get("input_tokens")),
            count(said.get("cached_input_tokens")),
            count(said.get("cache_write_input_tokens")),
            count(said.get("output_tokens")),
        )

    def add(self, more: Tokens) -> None:
        self.input += more.input
        self.cached += more.cached
        self.cache_write += more.cache_write
        self.output += more.output

    def most(self, other: Tokens) -> Tokens:
        """Of two counts of the same session, of which either can lack its end."""
        return Tokens(
            max(self.input, other.input),
            max(self.cached, other.cached),
            max(self.cache_write, other.cache_write),
            max(self.output, other.output),
        )

    def since(self, before: Tokens) -> Tokens:
        """Never less than nothing: Codex starts to count again after it shortened its context."""
        return Tokens(
            max(0, self.input - before.input),
            max(0, self.cached - before.cached),
            max(0, self.cache_write - before.cache_write),
            max(0, self.output - before.output),
        )


@dataclass
class Printed:
    """What a session printed, read to its end."""

    # The last thing that was said about a turn: that it started, completed or failed.
    last_turn: str = ""
    # Why it failed, if it says so.
    failure: str = ""
    answer: str = ""
    # Kinds of items that are more than talk.
    did: set[str] = field(default_factory=set)
    # Models that the provider named instead of the one that was asked for.
    rerouted: set[str] = field(default_factory=set)
    tokens: Tokens = field(default_factory=Tokens)
    unreadable: int = 0

    @property
    def is_complete(self) -> bool:
        return self.last_turn == "turn.completed"

    @property
    def end(self) -> str:
        return self.last_turn or "no report"


@dataclass
class Kept:
    """What Codex wrote down about its sessions."""

    # Those it asked for, one for each turn.
    models: set[str] = field(default_factory=set)
    tokens: Tokens = field(default_factory=Tokens)


def _objects(file: IO[bytes], most: int) -> Iterator[JsonObject | None]:
    """None for a line that is too long or is no JSON object."""
    read, goes_on = 0, False
    while line := file.readline(_LONGEST_LINE):
        read += len(line)
        if read > most:
            msg = f"more than {most} bytes"
            raise TooLargeError(msg)
        is_part, goes_on = goes_on, not line.endswith(b"\n") and len(line) == _LONGEST_LINE
        if goes_on:
            # Its last part, if there is one, belongs to it.
            if not is_part:
                yield None
            continue
        if is_part or not line.strip():
            continue
        try:
            yield parse_object(line, "a line")
        except HookFailure:
            yield None


def printed(file: IO[bytes], most: int = MOST_BYTES) -> Printed:
    """Raises TooLargeError."""
    found = Printed()
    for event in _objects(file, most):
        if event is None:
            found.unreadable += 1
            continue
        kind = as_text(event.get("type"))
        if kind.startswith("turn."):
            found.last_turn = kind
            found.failure = as_text(as_object(event.get("error")).get("message"))
            found.tokens.add(Tokens.of(as_object(event.get("usage"))))
        elif kind.startswith("item."):
            _note_item(found, as_object(event.get("item")), is_done=kind == "item.completed")
    return found


def _note_item(found: Printed, item: JsonObject, *, is_done: bool) -> None:
    kind = as_text(item.get("type"))
    if kind not in _TALK:
        found.did.add(kind[:_LONGEST_NAME] or "something without a name")
    elif kind == "agent_message" and is_done:
        found.answer = as_text(item.get("text"))
    elif kind == "error" and (other := _REROUTED.match(as_text(item.get("message")))):
        found.rerouted.add(other[1][:_LONGEST_NAME])


def _open(path: Path) -> IO[bytes] | None:
    """Only a file of its own. A link or a pipe is nothing that Codex made."""
    try:
        found = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(found).st_mode):
        os.close(found)
        return None
    return os.fdopen(found, "rb")


def kept(codex_home: Path, most: int = MOST_BYTES) -> Kept:
    """Of every session below ``codex_home``, helpers included. Raises TooLargeError."""
    found = Kept()
    for path in sorted((codex_home / "sessions").rglob("rollout-*.jsonl")):
        file = _open(path)
        if file is None:
            continue
        with file:
            most -= os.fstat(file.fileno()).st_size
            if most < 0:
                msg = "its sessions are too large to be read"
                raise TooLargeError(msg)
            _note_session(found, _objects(file, MOST_BYTES))
    return found


def _note_session(found: Kept, lines: Iterable[JsonObject | None]) -> None:
    before = Tokens()
    for line in lines:
        said = as_object((line or {}).get("payload"))
        kind = as_text((line or {}).get("type"))
        if kind == "turn_context" and (model := as_text(said.get("model"))):
            found.models.add(model[:_LONGEST_NAME])
        elif kind == "event_msg" and said.get("type") == "token_count":
            total = as_object(said.get("info")).get("total_token_usage")
            # Some of these are only about the limits of the plan.
            if isinstance(total, dict):
                now = Tokens.of(total)
                found.tokens.add(now.since(before))
                before = now
