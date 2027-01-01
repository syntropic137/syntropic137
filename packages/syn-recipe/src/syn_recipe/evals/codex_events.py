"""What ``codex exec --json`` prints, and what Codex writes down about a session.

One JSON object in each line. The names are from Codex's own source, tag rust-v0.179.0:
``exec/src/exec_events.rs`` for what it prints, ``history/src/rollout_payload.rs`` and
``protocol/src`` for what it keeps.
All of it is text from outside, so both a line and the whole have a largest size.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import IO, TYPE_CHECKING

from syn_recipe.evals.counts import count
from syn_recipe.runtime.hook_dispatch import HookFailure, as_object, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from syn_recipe.runtime.hook_dispatch import JsonObject

_LONGEST_LINE = 8 * 1024 * 1024
# Of what one session may print, and of all that Codex keeps about it.
MOST_BYTES = 512 * 1024 * 1024
_LONGEST_NAME = 200
# As exec/src/event_processor_with_jsonl_output.rs writes it, when the provider names another model
# than the one that was asked for.
_REROUTED = re.compile(r"model rerouted: .* -> (\S+) \(")
# All that a line can be. Any other could be about another model, so it is not passed over.
_PRINTED = frozenset(
    {"thread.started", "turn.started", "turn.completed", "turn.failed", "error"}
    | {"item.started", "item.updated", "item.completed"}
)


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# What it can keep, by the names in `_kind_of`: ``rollout/src/policy.rs`` says what that is. These
# hold no text that a model wrote as an answer.
_QUIET = _words(
    """
    session_meta dynamic_tools_updated turn_context token_usage_record world_state
    security_risk_score inter_agent_communication_metadata
    response_item/message/user response_item/message/developer response_item/message/system
    response_item/additional_tools response_item/configuration_update
    response_item/function_call_output response_item/custom_tool_call_output
    response_item/tool_search_output
    event_msg/task_started event_msg/turn_started event_msg/task_complete event_msg/turn_complete
    event_msg/turn_aborted event_msg/token_count event_msg/raw_response_completed
    event_msg/user_message event_msg/thread_goal_updated event_msg/thread_rolled_back
    event_msg/thread_settings_applied event_msg/context_compacted event_msg/entered_review_mode
    event_msg/patch_apply_end event_msg/mcp_tool_call_end event_msg/web_search_end
    event_msg/sub_agent_activity
    """
)
# And these do, or only a model makes them. The session has to say which one, and its tokens.
_ANSWERS = _words(
    """
    compacted inter_agent_communication retained_context realtime_item
    response_item/message/assistant response_item/agent_message response_item/reasoning
    response_item/local_shell_call response_item/function_call response_item/custom_tool_call
    response_item/tool_search_call response_item/web_search_call
    response_item/image_generation_call response_item/compaction response_item/context_compaction
    event_msg/agent_message event_msg/agent_reasoning event_msg/agent_reasoning_raw_content
    event_msg/exited_review_mode event_msg/item_completed event_msg/image_generation_end
    """
)
# What a session holds that only says something. Every other kind of item is something it did.
_TALK = ("agent_message", "reasoning", "error")


class _Bad(Enum):
    """A line that is no JSON object."""

    WRONG = "wrong"
    # The last one, without its end. A program that was stopped can leave one.
    CUT = "cut"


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
    # The last message that can be a final answer, and how many there are.
    answer: str = ""
    answers: int = 0
    # One of them was outside of a turn, or says that it is only a part.
    is_unclear: bool = False
    started: int = 0
    ended: int = 0
    # Kinds of items that are more than talk.
    did: set[str] = field(default_factory=set)
    # Models that the provider named instead of the one that was asked for.
    rerouted: set[str] = field(default_factory=set)
    # Whose session it is. There is one, or nobody knows whose answer this is.
    threads: set[str] = field(default_factory=set)
    # Something that only a model can have made, whether anybody counted its tokens or not.
    has_item: bool = False
    tokens: Tokens = field(default_factory=Tokens)
    unreadable: int = 0
    cut: int = 0

    @property
    def has_one_answer(self) -> bool:
        """One turn from its start to its end, and one final answer in it."""
        is_one = (self.started, self.ended, self.answers) == (1, 1, 1)
        return is_one and self.is_complete and not self.is_unclear

    @property
    def is_complete(self) -> bool:
        return self.last_turn == "turn.completed"

    @property
    def thread(self) -> str:
        """Empty if it names none, or more than one."""
        return next(iter(self.threads)) if len(self.threads) == 1 else ""

    @property
    def has_output(self) -> bool:
        # A line without its end can have been one. That alone is no reason against a session that
        # says which model ran.
        return self.has_item or bool(self.tokens.output or self.cut)

    @property
    def end(self) -> str:
        return self.last_turn or "no report"


@dataclass
class Thread:
    """What one session wrote down about itself."""

    id: str = ""
    has_model: bool = False
    has_answer: bool = False
    # The tokens of its answers.
    written: int = 0


@dataclass
class Kept:
    """What Codex wrote down about its sessions."""

    # Those it asked for, one for each turn.
    models: set[str] = field(default_factory=set)
    tokens: Tokens = field(default_factory=Tokens)
    # By the id that Codex prints too.
    threads: dict[str, Thread] = field(default_factory=dict)
    # Lines, files that Codex did not make, answers or tokens without a model, and sessions without
    # an id of their own.
    unreadable: int = 0
    # Also sessions with an answer whose tokens nobody counted: one that was stopped can be such.
    cut: int = 0

    @property
    def has_output(self) -> bool:
        return bool(self.tokens.output or self.cut) or any(
            t.has_answer for t in self.threads.values()
        )


def _objects(file: IO[bytes], most: int) -> Iterator[JsonObject | _Bad]:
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
                yield _Bad.WRONG
            continue
        if is_part or not line.strip():
            continue
        yield _object(line)


def _object(line: bytes) -> JsonObject | _Bad:
    try:
        return parse_object(line, "a line")
    except HookFailure:
        return _Bad.WRONG if line.endswith(b"\n") else _Bad.CUT


def _note_bad(found: Printed | Kept, line: _Bad) -> None:
    found.unreadable += line is _Bad.WRONG
    found.cut += line is _Bad.CUT


def printed(file: IO[bytes], most: int = MOST_BYTES) -> Printed:
    """Raises TooLargeError."""
    found = Printed()
    for event in _objects(file, most):
        if isinstance(event, _Bad):
            _note_bad(found, event)
            continue
        kind = as_text(event.get("type"))
        found.unreadable += kind not in _PRINTED
        if kind.startswith("turn."):
            found.last_turn = kind
            found.started += kind == "turn.started"
            found.ended += kind != "turn.started"
            found.failure = as_text(as_object(event.get("error")).get("message"))
            found.tokens.add(Tokens.of(as_object(event.get("usage"))))
        elif kind == "thread.started":
            found.threads.add(as_text(event.get("thread_id")))
        elif kind.startswith("item."):
            _note_item(found, as_object(event.get("item")), is_done=kind == "item.completed")
    return found


def _note_item(found: Printed, item: JsonObject, *, is_done: bool) -> None:
    kind = as_text(item.get("type"))
    found.has_item = found.has_item or kind != "error"
    if kind not in _TALK:
        found.did.add(kind[:_LONGEST_NAME] or "something without a name")
    elif kind == "agent_message" and is_done:
        _note_message(found, item)
    elif kind == "error" and (other := _REROUTED.match(as_text(item.get("message")))):
        found.rerouted.add(other[1][:_LONGEST_NAME])


def _note_message(found: Printed, message: JsonObject) -> None:
    """Not every model says what kind of message it is. Without that it can be the final one."""
    phase = message.get("phase")
    if phase == "commentary":
        return
    found.answers += 1
    found.answer = as_text(message.get("text"))
    if phase not in (None, "final_answer") or found.last_turn != "turn.started":
        found.is_unclear = True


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


def _sessions(place: Path, found: Kept) -> Iterator[Path]:
    """Codex makes no links there. It can pack an old session, which no trial has."""
    if place.is_symlink():
        found.unreadable += 1
        return

    def note(_: OSError) -> None:
        # A session that was stopped early may not have made the directory.
        found.unreadable += place.exists()

    for folder, folders, files in os.walk(place, onerror=note):
        found.unreadable += sum((Path(folder) / name).is_symlink() for name in folders)
        yield from (Path(folder) / name for name in sorted(files) if name.startswith("rollout-"))


def kept(codex_home: Path, most: int = MOST_BYTES) -> Kept:
    """Of every session below ``codex_home``, helpers included. Raises TooLargeError."""
    found = Kept()
    for path in _sessions(codex_home / "sessions", found):
        file = _open(path) if path.suffix == ".jsonl" else None
        if file is None:
            found.unreadable += 1
            continue
        with file:
            most -= os.fstat(file.fileno()).st_size
            if most < 0:
                msg = "its sessions are too large to be read"
                raise TooLargeError(msg)
            _note_session(found, _objects(file, MOST_BYTES))
    return found


def _note_session(found: Kept, lines: Iterable[JsonObject | _Bad]) -> None:
    """By itself: what one session lacks is not made up for by another."""
    session, is_empty = _Session(found), True
    for line in lines:
        is_empty = False
        if isinstance(line, _Bad):
            _note_bad(found, line)
        else:
            session.note(as_text(line.get("type")), as_object(line.get("payload")))
    its = session.thread
    found.cut += its.has_answer and not its.written
    if not is_empty:
        # Codex makes one file for each thread, and says in it which one that is.
        found.unreadable += not its.id or its.id in found.threads
        found.threads.setdefault(its.id, its)


@dataclass
class _Session:
    found: Kept
    thread: Thread = field(default_factory=Thread)
    before: Tokens = field(default_factory=Tokens)

    def note(self, kind: str, said: JsonObject) -> None:
        name = _kind_of(kind, said)
        self.found.unreadable += name not in _QUIET | _ANSWERS
        if name in _ANSWERS or as_text(said.get("last_agent_message")):
            self.thread.has_answer = True
            self.found.unreadable += not self.thread.has_model
        if kind == "turn_context":
            self.thread.has_model = self._name(said)
            self.found.unreadable += not self.thread.has_model
        elif kind == "session_meta":
            self._identify(as_text(said.get("id")))
        elif kind == "token_usage_record":
            # It may leave the model out.
            self._name(said)
        elif kind == "event_msg" and (now := _total(said)):
            self._count(now)

    def _identify(self, name: str) -> None:
        """Not by ``session_id``, which is the id of the first thread also in a helper's file."""
        self.found.unreadable += self.thread.id not in ("", name)
        self.thread.id = name

    def _name(self, said: JsonObject) -> bool:
        model = as_text(said.get("model"))[:_LONGEST_NAME]
        self.found.models |= {model} - {""}
        return bool(model)

    def _count(self, now: Tokens) -> None:
        more = now.since(self.before)
        self.found.tokens.add(more)
        self.before = now
        self.thread.written += more.output
        # Somebody was asked for these, and it does not say who.
        self.found.unreadable += not self.thread.has_model


def _kind_of(kind: str, said: JsonObject) -> str:
    """A message has a role, and who wrote it depends on that."""
    if kind not in ("response_item", "event_msg"):
        return kind
    inner = as_text(said.get("type"))
    role = f"/{as_text(said.get('role'))}" if inner == "message" else ""
    return f"{kind}/{inner}{role}"


def _total(said: JsonObject) -> Tokens | None:
    """None for what has no tokens, such as a count that is only about the limits of the plan."""
    total = as_object(said.get("info")).get("total_token_usage")
    is_count = said.get("type") == "token_count" and isinstance(total, dict)
    return Tokens.of(as_object(total)) if is_count else None
