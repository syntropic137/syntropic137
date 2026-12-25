"""Pi, whose hooks are an in-process TypeScript extension rather than commands."""

from __future__ import annotations

from importlib import resources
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
)
from syn_recipe.capabilities import Harness, Support, Tier
from syn_recipe.manifest import Capability, Hook, OnFailure

if TYPE_CHECKING:
    from collections.abc import Mapping

    from syn_recipe.runtime.hook_dispatch import JsonValue


# conformance/probe.py, 2026-12-25, with the scripted model
_PROBED = "1.11.0"


class PiAdapter:
    harness = Harness.PI
    support: Mapping[Capability, Support] = {
        Capability.SESSION_START_CONTEXT: Support(
            Tier.ENFORCED, "before_agent_start returns a message", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_BLOCK: Support(
            Tier.ENFORCED, "tool_call returns block: true", probed_on=_PROBED
        ),
        Capability.PRE_TOOL_CONTEXT: Support(
            Tier.UNSUPPORTED, "tool_call can block or rewrite a call, not add context"
        ),
        Capability.PRE_TOOL_FAIL_CLOSED: Support(
            Tier.ENFORCED,
            "the shell guard denies, and Pi blocks a call whose handler throws",
            probed_on=_PROBED,
        ),
        Capability.POST_TOOL_CONTEXT: Support(
            Tier.ENFORCED, "tool_result appends to the content", probed_on=_PROBED
        ),
        Capability.STOP_CONTINUE: Support(
            Tier.ENFORCED, "agent_before_settle requests a continuation", probed_on=_PROBED
        ),
    }

    def compile(self, hooks: tuple[Hook, ...], layout: Layout) -> NativeConfig:
        handlers: list[JsonValue] = [
            {
                "event": hook.event.value,
                "command": hook_command(self.harness, layout, hook, {"deny": blocked_text(hook)}),
                "timeoutMs": harness_timeout_s(hook) * 1000,
                "failClosed": hook.on_failure is OnFailure.DENY,
            }
            for hook in hooks
        ]
        extension = resources.files("syn_recipe.runtime").joinpath("pi_extension.ts").read_text()
        return NativeConfig(
            files=(
                NativeFile(Root.BUNDLE, "pi/extension.ts", extension),
                NativeFile(Root.BUNDLE, "pi/handlers.json", as_json({"handlers": handlers})),
            ),
            argv=("--extension", f"{layout.bundle}/pi/extension.ts"),
        )
