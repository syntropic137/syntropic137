"""How Codex is started, for an arm and for a judge.

Each flag and setting was read in Codex's source, tag rust-v0.179.0: ``exec/src/cli.rs``,
``exec/src/launch_flags.rs``, ``utils/cli/src/shared_options.rs``, ``config/src/config_toml.rs`` and
``features/src/lib.rs``. Codex refuses to start with a flag or a feature that it does not know, but
it ignores a setting that it does not know. So read those again before a newer version is used.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from syn_recipe.capabilities import release

if TYPE_CHECKING:
    from collections.abc import Mapping

# 0.160.1 does not know all of them.
_READ_IN = "0.179.0"
# Of the project's AGENTS.md. It is Codex's own default, named here so that it stays.
MOST_INSTRUCTIONS = 32 * 1024

# Nothing from the machine: neither its settings nor its command rules. The login stays.
_ALONE = ("--ignore-user-config", "--ignore-rules")
# Codex reports the tokens and the model of a session's own thread, and not those of its helpers.
_NO_HELPERS = "--no-subagents"

# What an agent's shell commands may touch, in Codex's own sandbox inside of ours. With the network,
# because without it Codex also forbids them the socket of the build broker.
_COMMANDS: Mapping[str, str | bool] = {
    "sandbox_mode": "workspace-write",
    "sandbox_workspace_write.network_access": True,
}
# With another login it ends, and first deletes that login from its CODEX_HOME. So this is only
# for a CODEX_HOME of the runner's own, where the file is a copy or a link.
_ON_A_PLAN: Mapping[str, str] = {"forced_login_method": "chatgpt"}
_ARM: Mapping[str, str | bool | int] = {
    **_COMMANDS,
    # There is nobody to ask. What its sandbox forbids fails.
    "approval_policy": "never",
    **_ON_A_PLAN,
    # The provider runs it, so no hook of a recipe can see it.
    "web_search": "disabled",
    # Every arm gets the project's AGENTS.md.
    "project_doc_max_bytes": MOST_INSTRUCTIONS,
}
_JUDGE: Mapping[str, str | bool | int] = {
    **_ON_A_PLAN,
    "approval_policy": "never",
    "web_search": "disabled",
    "project_doc_max_bytes": 0,
    "tools.update_plan.enabled": False,
    "tools.experimental_request_user_input.enabled": False,
    "skills.include_instructions": False,
    "include_environment_context": False,
    "include_permissions_instructions": False,
}
# Apps and plugins bring tools of the account, which can look things up.
_NOT_FOR_ARMS = ("apps", "plugins")
_NOT_FOR_JUDGES = (
    *_NOT_FOR_ARMS,
    *("shell_tool", "view_image", "image_generation", "sleep_tool", "tool_suggest", "hooks"),
    *("goals", "model_catalog_lookup", "browser_use", "computer_use"),
)


def too_old(version: str) -> str:
    """Why this Codex cannot be started like this, or empty."""
    if release(version) >= release(_READ_IN):
        return ""
    return (
        f"codex {version} does not know every flag it would get; use {_READ_IN} or a newer release"
    )


def _set(settings: Mapping[str, str | bool | int]) -> list[str]:
    # A JSON string, number or boolean is one in TOML too.
    said = (f"{name}={json.dumps(value, ensure_ascii=False)}" for name, value in settings.items())
    return [part for setting in said for part in ("-c", setting)]


def _without(features: tuple[str, ...]) -> list[str]:
    return [part for feature in features for part in ("--disable", feature)]


def for_an_arm(model: str, effort: str, prompt: str, hooks: tuple[str, ...]) -> list[str]:
    """``hooks`` are the flags of the compiled recipe."""
    return [
        *("codex", "exec", "--json", "--model", model),
        *(*_ALONE, _NO_HELPERS, *_without(_NOT_FOR_ARMS)),
        *_set({**_ARM, "model_reasoning_effort": effort}),
        *hooks,
        # A prompt can begin with a dash.
        *("--", prompt),
    ]


def for_a_command(*command: str) -> list[str]:
    """Runs ``command`` as an arm's shell would. No model is asked."""
    return ["codex", *_set(_COMMANDS), "sandbox", "--", *command]


def for_a_judge(model: str, instructions: str) -> list[str]:
    """Without the program. What it has to judge comes on stdin.

    ``instructions`` take the place of Codex's own. It is not ``--ephemeral``: only what it
    writes down about the session names the model.
    """
    return [
        *("exec", "--json", "--model", model, "--sandbox", "read-only"),
        *(*_ALONE, _NO_HELPERS, "--skip-git-repo-check", *_without(_NOT_FOR_JUDGES)),
        *_set({**_JUDGE, "instructions": instructions}),
        "-",
    ]


def for_the_login() -> tuple[str, ...]:
    """Asks which login there is. It has no --ignore-user-config, and `-c` is for every command."""
    return ("login", "status", *_set(_ON_A_PLAN))
