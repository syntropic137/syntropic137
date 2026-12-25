"""Antigravity CLI (``agy``)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from syn_recipe.adapters.base import (
    Layout,
    NativeConfig,
    NativeFile,
    Root,
    as_json,
    blocked_text,
    drain_command,
    harness_timeout_s,
    hook_command,
    of_event,
)
from syn_recipe.capabilities import Harness, Support, Tier
from syn_recipe.manifest import Capability, Hook, HookEvent, OnFailure, ToolKind

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

_TOOL_NAMES: Mapping[ToolKind, str] = {
    ToolKind.SHELL: "run_command",
    ToolKind.READ: "read_file",
    ToolKind.WRITE: "write_file",
    ToolKind.EDIT: "edit_file",
}


# conformance/probe.py, 2026-12-25
_PROBED = "1.6.4"


class AntigravityAdapter:
    harness = Harness.ANTIGRAVITY
    support: Mapping[Capability, Support] = {
        Capability.SESSION_START_CONTEXT: Support(
            Tier.ENFORCED, "SessionStart injectSteps", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_BLOCK: Support(
            Tier.ENFORCED, "PreToolUse decision: deny", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_CONTEXT: Support(
            Tier.UNSUPPORTED, "PreToolUse can allow, deny or rewrite a call, not add context"
        ),
        Capability.PRE_TOOL_FAIL_CLOSED: Support(
            Tier.ENFORCED,
            "the shell guard denies; agy itself lets the call run when a workspace hook fails",
            probed_on=_PROBED,
        ),
        Capability.POST_TOOL_CONTEXT: Support(
            Tier.ENFORCED,
            "queued by PostToolUse, injected by the next PreInvocation",
            probed_on=_PROBED,
        ),
        Capability.STOP_CONTINUE: Support(
            Tier.ENFORCED, "Stop decision: continue", probed_on=_PROBED
        ),
    }

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        events: JsonObject = {}
        for event, native_name in (
            (HookEvent.SESSION_START, "SessionStart"),
            (HookEvent.PRE_TOOL, "PreToolUse"),
            (HookEvent.POST_TOOL, "PostToolUse"),
            (HookEvent.STOP, "Stop"),
        ):
            entries = [self._entry(hook, layout) for hook in of_event(hooks, event)]
            if entries:
                events[native_name] = entries
        if HookEvent.POST_TOOL in {h.event for h in hooks}:
            events["PreInvocation"] = [
                {"type": "command", "command": drain_command(self.harness, layout), "timeout": 10}
            ]
        # agy has no flag that loads hooks from another directory, so this one file has
        # to sit in the workspace. The agent can write there: keep it out of the diff.
        return NativeConfig(
            files=(
                NativeFile(Root.WORKSPACE, ".agents/hooks.json", as_json({"syn-recipe": events})),
            )
        )

    def _entry(self, hook: Hook, layout: Layout) -> JsonValue:
        deny: JsonObject = {"decision": "deny", "reason": blocked_text(hook)}
        handler: JsonObject = {
            "type": "command",
            "command": hook_command(self.harness, layout, hook, deny),
            "timeout": harness_timeout_s(hook),
        }
        if hook.match is None:
            return handler
        # As in the Claude adapter, a guard sees every call. MCP tool names are not
        # documented, so a hook on MCP does too and the dispatcher classifies the call.
        see_all = hook.on_failure is OnFailure.DENY or ToolKind.MCP in hook.match.tools
        matcher = "*" if see_all else "|".join(_TOOL_NAMES[k] for k in hook.match.tools)
        return {"matcher": matcher, "hooks": [handler]}
