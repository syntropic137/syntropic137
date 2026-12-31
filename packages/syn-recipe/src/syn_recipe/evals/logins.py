"""Whether a program is logged in with a coding plan. The program is asked, never its files."""

from __future__ import annotations

import subprocess
import tempfile
from typing import TYPE_CHECKING, Literal

from syn_recipe.capabilities import Harness
from syn_recipe.runtime.hook_dispatch import HookFailure, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

Login = Literal["plan", "not checked"]

# Asks no model. Its JSON names the kind: code.claude.com/docs/en/cli-reference.
CLAUDE_STATUS = ("auth", "status")
_KINDS = ("none", "claude.ai", "oauth_token", "api_key", "api_key_helper", "third_party")
_PLAN_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
_LIMIT_S = 60
_MOST_BYTES = 64 * 1024


def of_an_arm(harness: Harness) -> Login:
    """What is known once a session has started. ``agy login --status`` names no kind of login."""
    return "plan" if harness in (Harness.CLAUDE, Harness.CODEX) else "not checked"


def objection_to_claude(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> str:
    """Empty if it is the login of a plan. The rest of its answer names the account: not shown."""
    kind = _kind(argv, env, cwd)
    # With that variable it is the token of `claude setup-token`. Without it, nothing says that the
    # token is not from an account that is billed by use.
    if kind == "claude.ai" or (kind == "oauth_token" and env.get(_PLAN_TOKEN)):
        return ""
    return (
        f"claude has to be logged in with a coding plan, and `claude auth status` says: {kind}. "
        f"Log in with a claude.ai account, or for an arm pass {_PLAN_TOKEN}"
    )


def _kind(argv: Sequence[str], env: Mapping[str, str], cwd: Path) -> str:
    with tempfile.TemporaryFile() as said:
        try:
            subprocess.run(
                argv,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=said,
                stderr=subprocess.DEVNULL,
                timeout=_LIMIT_S,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return "nothing"
        said.seek(0)
        raw = said.read(_MOST_BYTES + 1)
    try:
        kind = as_text(parse_object(raw, "the status").get("authMethod"))
    except HookFailure:
        return "nothing that can be read"
    return kind if len(raw) <= _MOST_BYTES and kind in _KINDS else "nothing that is known here"
