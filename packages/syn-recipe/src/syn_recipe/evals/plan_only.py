"""Models run on a coding plan here, never on a key that is billed by use."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from syn_recipe.evals.sandbox import SandboxError

if TYPE_CHECKING:
    from collections.abc import Iterable

PAID_BY_USE = re.compile(
    # The login of a plan, whose name also ends in AUTH_TOKEN.
    r"(?!CLAUDE_CODE_OAUTH_TOKEN$)"
    r"((ANTHROPIC|CLAUDE|OPENAI|CODEX|GEMINI|GOOGLE|ANTIGRAVITY|AZURE|VERTEX)\w*(API_?KEY|AUTH_TOKEN)"
    # Other providers, from code.claude.com/docs/en/env-vars. By name, because
    # CLAUDE_CODE_USE_POWERSHELL_TOOL is something else.
    r"|CLAUDE_CODE_USE_(ANTHROPIC_AWS|ANTHROPIC_GOOGLE_CLOUD|BEDROCK|FOUNDRY|MANTLE|VERTEX)"
    r"|GOOGLE_APPLICATION_CREDENTIALS)",
    re.IGNORECASE,
)


def _paid_by_use(names: Iterable[str]) -> list[str]:
    return sorted({name for name in names if PAID_BY_USE.fullmatch(name)})


def api_keys() -> list[str]:
    """The names of those that are set, and never a value."""
    return _paid_by_use(os.environ)


def refuse_for_arms(handed: Iterable[str]) -> None:
    """``handed`` are the variables that the agents would get, set or not."""
    if found := _paid_by_use(handed):
        msg = (
            f"an arm runs on a coding plan, never on an API key; do not pass {', '.join(found)} "
            "to the agent, but the login of a plan"
        )
        raise SandboxError(msg)
    if found := api_keys():
        msg = f"an arm runs on a coding plan, never on an API key; unset {', '.join(found)}"
        raise SandboxError(msg)
