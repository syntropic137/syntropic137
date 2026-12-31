"""Claude Code and Codex, which share one hook wire format."""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.adapters.base import (
    Layout,
    NativeConfig,
    NativeFile,
    Root,
    as_json,
    blocked_text,
    harness_timeout_s,
    hook_command,
    of_event,
)
from syn_recipe.capabilities import Harness, Support, Tier
from syn_recipe.manifest import Capability, Effect, Hook, HookEvent, OnFailure, ToolKind

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

_EVENT_NAMES = {
    HookEvent.SESSION_START: "SessionStart",
    HookEvent.PRE_TOOL: "PreToolUse",
    HookEvent.POST_TOOL: "PostToolUse",
    HookEvent.STOP: "Stop",
}


def _matcher(hook: Hook, names: Mapping[ToolKind, tuple[str, ...]]) -> str | None:
    if hook.match is None:
        return None
    if hook.on_failure is OnFailure.DENY:
        # A matcher is a list of names, and a renamed tool is not on it. A guard that
        # must not be missed sees every call and lets the dispatcher classify it.
        return "*"
    return "|".join(name for kind in hook.match.tools for name in names[kind])


def _hooks_object(
    harness: Harness,
    hooks: tuple[Hook, ...],
    layout: Layout,
    names: Mapping[ToolKind, tuple[str, ...]],
    context: JsonObject | None = None,
) -> JsonObject:
    """``context`` is what a handler that adds context needs besides."""
    events: JsonObject = {}
    for event, native_name in _EVENT_NAMES.items():
        groups: list[JsonValue] = []
        for hook in of_event(hooks, event):
            deny: JsonObject = {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": blocked_text(hook),
                }
            }
            handler: JsonObject = {
                "type": "command",
                "command": hook_command(harness, layout, hook, deny),
                "timeout": harness_timeout_s(hook),
            }
            if hook.on_failure is OnFailure.DENY:
                handler["onFailure"] = "block"
            if context and hook.effect is Effect.CONTEXT:
                handler |= context
            group: JsonObject = {"hooks": [handler]}
            matcher = _matcher(hook, names)
            if matcher is not None:
                group["matcher"] = matcher
            groups.append(group)
        if groups:
            events[native_name] = groups
    return events


# conformance/probe.py, 2026-12-25
_PROBED = "2.1.358"


class ClaudeAdapter:
    harness = Harness.CLAUDE
    support: Mapping[Capability, Support] = {
        Capability.SESSION_START_CONTEXT: Support(
            Tier.ENFORCED, "SessionStart hookSpecificOutput.additionalContext", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_BLOCK: Support(
            Tier.ENFORCED, "PreToolUse permissionDecision: deny", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_CONTEXT: Support(
            Tier.ENFORCED, "PreToolUse hookSpecificOutput.additionalContext", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_FAIL_CLOSED: Support(
            Tier.ENFORCED,
            "the shell guard denies, and onFailure: block covers the shell itself",
            probed_on=_PROBED,
        ),
        Capability.POST_TOOL_CONTEXT: Support(
            Tier.ENFORCED, "PostToolUse hookSpecificOutput.additionalContext", probed_on=_PROBED
        ),
        Capability.STOP_CONTINUE: Support(Tier.ENFORCED, "Stop decision: block", probed_on=_PROBED),
    }
    _names: Mapping[ToolKind, tuple[str, ...]] = {
        ToolKind.SHELL: ("Bash",),
        ToolKind.READ: ("Read", "Grep", "Glob"),
        ToolKind.WRITE: ("Write",),
        ToolKind.EDIT: ("Edit", "NotebookEdit"),
        ToolKind.MCP: ("mcp__.*",),
    }

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        settings: JsonObject = {"hooks": _hooks_object(self.harness, hooks, layout, self._names)}
        return NativeConfig(
            files=(NativeFile(Root.BUNDLE, "claude-settings.json", as_json(settings)),),
            argv=("--settings", f"{layout.bundle}/claude-settings.json"),
        )


class CodexAdapter:
    """Advisory until ``tests/test_codex_probe.py`` has run green: README.md, "Prove a harness".

    What is said here about Codex was read in its source at tag rust-v0.160.1. The workspace image
    may have another version: the probe prints it.
    """

    harness = Harness.CODEX
    support: Mapping[Capability, Support] = {
        Capability.SESSION_START_CONTEXT: Support(
            Tier.ADVISORY, "SessionStart hookSpecificOutput.additionalContext"
        ),
        Capability.PRE_TOOL_BLOCK: Support(
            Tier.ADVISORY,
            "PreToolUse permissionDecision: deny; not for hosted tools such as web search, nor for "
            "write_stdin, which types into a command that already runs",
        ),
        Capability.PRE_TOOL_CONTEXT: Support(
            Tier.ADVISORY, "PreToolUse hookSpecificOutput.additionalContext"
        ),
        Capability.PRE_TOOL_FAIL_CLOSED: Support(
            Tier.ADVISORY,
            "the shell guard denies; codex 0.160.1 itself continues the call on any hook error, "
            "and onFailure: block covers the shell itself only in a codex that knows it (0.179.0)",
        ),
        Capability.POST_TOOL_CONTEXT: Support(
            Tier.ADVISORY, "PostToolUse hookSpecificOutput.additionalContext"
        ),
        Capability.STOP_CONTINUE: Support(Tier.ADVISORY, "Stop decision: block"),
    }
    _names: Mapping[ToolKind, tuple[str, ...]] = {
        ToolKind.SHELL: ("Bash",),
        # Codex reads files through its shell, so a read hook has nothing to match.
        ToolKind.READ: (),
        ToolKind.WRITE: ("apply_patch",),
        ToolKind.EDIT: ("apply_patch",),
        ToolKind.MCP: ("mcp__.*",),
    }

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        for hook in hooks:
            if hook.match and ToolKind.READ in hook.match.tools:
                msg = f"hook {hook.id}: codex has no read tool to hook, it reads through its shell"
                raise ValueError(msg)
        # Codex shows the model only a preview of a context above about 2,500 tokens, counted in
        # bytes. The dispatcher has a limit of its own, in letters. 0 is no limit.
        whole: JsonObject = {"additionalContextLimit": 0}
        doc: JsonObject = {"hooks": _hooks_object(self.harness, hooks, layout, self._names, whole)}
        return NativeConfig(
            files=(NativeFile(Root.BUNDLE, "codex-home/hooks.json", as_json(doc)),),
            # Codex skips hooks nobody has trusted. A fresh CODEX_HOME trusts no project,
            # so with it this flag only reaches the hooks in this bundle, and any in /etc/codex.
            # Codex also writes to CODEX_HOME, so where the bundle is read-only the caller points it
            # at a copy, new for each start and compared with this: README.md, "Launch an agent".
            argv=("--dangerously-bypass-hook-trust",),
            env=(("CODEX_HOME", f"{layout.bundle}/codex-home"),),
        )
