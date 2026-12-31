"""What a harness adapter is, and the shell guard every adapter wraps a hook in."""

from __future__ import annotations

import json
import math
import shlex
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from syn_recipe.manifest import Hook, HookEvent, OnFailure
from syn_recipe.runtime.hook_dispatch import ANSWER_MARK

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.capabilities import Harness, Support
    from syn_recipe.manifest import Capability
    from syn_recipe.runtime.hook_dispatch import JsonObject

# Python start-up on a loaded host, on top of the hook's own timeout.
_START_MARGIN_S = 5
# The harness's timeout must be the last one to fire: when it fires, the harness decides.
_HARNESS_MARGIN_S = 5
# sh pattern for a JSON object.
_ANY_OBJECT = "'{'*'}'"


@dataclass(frozen=True)
class Layout:
    """Absolute paths as the harness will see them, which may be inside a container."""

    bundle: str
    state: str
    workspace: str
    python: str = "python3"
    # Put before every hook command, for example to give it a clean environment.
    start: tuple[str, ...] = ()
    # The commit that the agent started from, for a hook that asks what the agent changed.
    base: str | None = None

    def __post_init__(self) -> None:
        for path in (self.bundle, self.state, self.workspace):
            if not path.startswith("/"):
                msg = f"layout paths must be absolute: {path}"
                raise ValueError(msg)


class Root(StrEnum):
    BUNDLE = "bundle"
    WORKSPACE = "workspace"


@dataclass(frozen=True)
class NativeFile:
    """One file in the harness's own format."""

    root: Root
    path: str
    content: str


@dataclass(frozen=True)
class NativeConfig:
    files: tuple[NativeFile, ...]
    argv: tuple[str, ...] = ()
    env: tuple[tuple[str, str], ...] = ()


class HarnessAdapter(Protocol):
    """Everything harness-specific at launch time. The wire formats are in hook_dispatch."""

    @property
    def harness(self) -> Harness: ...

    @property
    def support(self) -> Mapping[Capability, Support]: ...

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig: ...


def as_json(value: JsonObject) -> str:
    return json.dumps(value, indent=2) + "\n"


def blocked_text(hook: Hook) -> str:
    return f"{hook.id} did not run (missing, crashed or timed out), so this call is blocked"


def watchdog_s(hook: Hook) -> int:
    return math.ceil(hook.timeout_ms / 1000) + _START_MARGIN_S


def harness_timeout_s(hook: Hook) -> int:
    return watchdog_s(hook) + _HARNESS_MARGIN_S


def _guarded(command: list[str], seconds: int, fallback: str, answer: str) -> str:
    """POSIX sh that always answers, whatever happens to ``command``.

    Harnesses run hook commands through ``sh`` and most let the call proceed when the
    command fails. So a missing, crashed or hung dispatcher is turned here into the answer
    the hook asked for. ``answer`` is the sh pattern an objection has to match. No
    objection is printed as nothing: some harnesses read ``{}`` as approval.

    How it stays bounded, with nothing but ``sleep``, because ``timeout`` and ``perl`` are not
    on every image:

    - The watchdog kills the dispatcher when ``sleep`` ends for any reason, so a missing or
      broken ``sleep`` refuses at once instead of removing the deadline.
    - The reader stops at the ``exit:`` line. A process the dispatcher left behind can keep
      the pipe open without anybody waiting for it. It never gets the harness's stderr, which
      the harness may wait for. What went wrong is in ``hooks.jsonl``.
    - fd 3 carries stdin past sh, which gives background commands /dev/null. It is opened
      inside the substitution, so a closed stdin also ends in the fallback.
    """
    run = (
        f"{shlex.join(command)} <&3 3<&- 2>/dev/null & p=$!; exec 3<&-; "
        f"( trap 'kill $z; exit' TERM; sleep {seconds} & z=$!; wait $z; kill -9 $p ) "
        "</dev/null >/dev/null 2>&1 & w=$!; "
        "wait $p; s=$?; kill $w 2>/dev/null; echo; echo exit:$s"
    )
    # Patterns with both parentheses: bash 3.2, which is /bin/sh on macOS, cannot parse a
    # lone ")" inside "$( )".
    read = (
        "a=; while IFS= read -r l; do case $l in "
        "(exit:0) printf '%s' \"$a\"; break;; (exit:*) break;; (*) a=$a$l;; esac; done"
    )
    return (
        f"o=$( exec 3<&0; {{ {run}; }} | {{ {read}; }} ); "
        f"case $o in '{ANSWER_MARK}{{}}') ;; "
        f"'{ANSWER_MARK}'{answer}) printf '%s\\n' \"${{o#{ANSWER_MARK}}}\";; "
        f"*) printf '%s' {shlex.quote(fallback)};; esac; exit 0"
    )


def _dispatcher(harness: Harness, layout: Layout, *what: str) -> list[str]:
    return [
        *layout.start,
        layout.python,
        "-I",
        f"{layout.bundle}/hook_dispatch.py",
        "--bundle",
        layout.bundle,
        "--state",
        layout.state,
        "--harness",
        harness.value,
        *what,
    ]


def hook_command(harness: Harness, layout: Layout, hook: Hook, deny: JsonObject) -> str:
    """The shell command for one hook. ``deny`` is this harness's way to refuse a call."""
    fallback, answer = "", _ANY_OBJECT
    if hook.on_failure is OnFailure.DENY:
        # The dispatcher builds its refusals the same way, so all but the reason is known.
        fallback = json.dumps(deny)
        start, end = fallback.split(json.dumps(blocked_text(hook))[1:-1])
        answer = f"{shlex.quote(start)}?*{shlex.quote(end)}"
    command = _dispatcher(harness, layout, "--hook", hook.id)
    return _guarded(command, watchdog_s(hook), fallback, answer)


def drain_command(harness: Harness, layout: Layout) -> str:
    return _guarded(_dispatcher(harness, layout, "--drain"), _START_MARGIN_S, "", _ANY_OBJECT)


def of_event(hooks: tuple[Hook, ...], event: HookEvent) -> tuple[Hook, ...]:
    return tuple(h for h in hooks if h.event is event)
