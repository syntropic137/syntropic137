"""Models run on a coding plan here, never on a key that is billed by use."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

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

# The values of settings would be kept as a digest that can be checked by guessing, and a renewed
# login would stop the experiment.
_LOGIN = re.compile(
    r"(ANTHROPIC|CLAUDE|OPENAI|CODEX|GEMINI|GOOGLE|ANTIGRAVITY)\w*TOKEN", re.IGNORECASE
)


def _paid_by_use(names: Iterable[str]) -> list[str]:
    return sorted({name for name in names if PAID_BY_USE.fullmatch(name)})


def api_keys() -> list[str]:
    """The names of those that are set, and never a value."""
    return _paid_by_use(os.environ)


def objection(option: str, names: Iterable[str]) -> str:
    """Why this option may not hand these variables to an agent or a build tool, or empty."""
    names = list(names)
    if found := _paid_by_use(names):
        return (
            "evals run on a coding plan, never on an API key; do not pass "
            f"{', '.join(found)} with {option}, but the login of a plan"
        )
    logins = [name for name in names if _LOGIN.fullmatch(name)]
    if logins and option.endswith("-env"):
        secret = option.removesuffix("-env") + "-secret"
        return f"{logins[0]} is a login; hand it over with {secret}, not {option}"
    return ""
