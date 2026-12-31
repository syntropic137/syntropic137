"""Models run on a coding plan here, never on a key that is billed by use."""

from __future__ import annotations

import os
import re

PAID_BY_USE = re.compile(
    r"(ANTHROPIC|CLAUDE|OPENAI|CODEX|GEMINI|GOOGLE|ANTIGRAVITY|AZURE|VERTEX)\w*(API_?KEY|AUTH_TOKEN)"
    r"|CLAUDE_CODE_USE_\w+|GOOGLE_APPLICATION_CREDENTIALS",
    re.IGNORECASE,
)


def api_keys() -> list[str]:
    """The names of those that are set, and never a value."""
    return sorted(name for name in os.environ if PAID_BY_USE.fullmatch(name))
