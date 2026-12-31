"""Whether a program is logged in with a coding plan. The program is asked, never its files."""

from __future__ import annotations

import re
import subprocess
import tempfile
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from syn_recipe.capabilities import Harness
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.runtime.hook_dispatch import HookFailure, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

State = Literal["plan checked", "plan stated", "unknown"]

_PLAN_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
_LIMIT_S = 60
_MOST_BYTES = 64 * 1024
_UNKNOWN = "nothing that is known here"


class NoPlanError(Exception):
    """It is not known to be the login of a plan. The message shows no more than its kind."""


# --- What the programs say ----------------------------------------------------------------

_CLAUDE_PLANS = ("claude.ai", "oauth_token")
_CLAUDE_OTHERS = ("none", "api_key", "api_key_helper", "third_party")


def _claude_kind(out: bytes, _: bytes) -> str:
    """``authMethod`` is in code.claude.com/docs/en/cli-reference, ``loggedIn`` in 2.1.358 itself."""
    try:
        said = parse_object(out, "the status")
    except HookFailure:
        return "nothing that can be read"
    kind = as_text(said.get("authMethod"))
    if kind not in (*_CLAUDE_PLANS, *_CLAUDE_OTHERS):
        return _UNKNOWN
    return kind if said.get("loggedIn") is True or kind in _CLAUDE_OTHERS else "not logged in"


# As cli/src/login.rs in Codex's source writes them, tag rust-v0.179.0. These are the kinds that
# ``forced_login_method="chatgpt"`` lets through.
_CODEX_PLANS = (
    "Logged in using ChatGPT",
    "Logged in using access token",
    "Logged in using personal access token",
)
_CODEX_SAYS = ("Logged in", "Not logged in", "API key", "Error")


def _codex_kind(_: bytes, err: bytes) -> str:
    """One whole line. Warnings can be beside it. Not repeated: it can show a part of a key."""
    lines = err.decode(errors="replace").splitlines(keepends=True)
    said = [line for line in lines if line.startswith(_CODEX_SAYS)]
    is_plan = len(said) == 1 and said[0].endswith("\n") and said[0].strip() in _CODEX_PLANS
    return said[0].strip() if is_plan else "something else than the login of a plan"


@dataclass(frozen=True)
class _Status:
    """A command that asks no model."""

    argv: tuple[str, ...]
    kind: Callable[[bytes, bytes], str]
    plans: tuple[str, ...]


# Antigravity is missing: `agy login --status` says only whether there is a login, not which kind.
_STATUS = {
    Harness.CLAUDE: _Status(("auth", "status"), _claude_kind, _CLAUDE_PLANS),
    Harness.CODEX: _Status(("login", "status"), _codex_kind, _CODEX_PLANS),
}


# --- Around a session ---------------------------------------------------------------------


def command(which: Harness, program: str) -> list[str] | None:
    """None if the program cannot say which kind of login it has."""
    return [program, *_STATUS[which].argv] if which in _STATUS else None


@dataclass(frozen=True)
class Login:
    """That of one session. ``argv`` is `command`, started just as the session is."""

    which: Harness
    argv: list[str]
    env: Mapping[str, str]
    cwd: Path

    def kind(self) -> str:
        """Asked anew each time. Raises NoPlanError for anything but the login of a plan."""
        status = _STATUS[self.which]
        kind = self._said(status)
        # With that variable it is the token of `claude setup-token`. Without it, nothing says that
        # the token is not from an account that is billed by use.
        is_plan = kind != "oauth_token" or bool(self.env.get(_PLAN_TOKEN))
        if kind in status.plans and is_plan:
            return kind
        msg = (
            f"{self.which} has to be logged in with a coding plan, and its "
            f"`{' '.join(status.argv)}` says: {kind}"
        )
        raise NoPlanError(msg)

    def objection(self, before: str) -> str:
        """After the session: why it may not have run on the login from ``before``, or empty."""
        try:
            now = self.kind()
        except NoPlanError as err:
            return f"the login is not the same after the session: {err}"
        return "" if now == before else f"the login changed in the session: {before}, then {now}"

    def _said(self, status: _Status) -> str:
        with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            try:
                done = subprocess.run(
                    self.argv,
                    cwd=self.cwd,
                    env=self.env,
                    stdin=subprocess.DEVNULL,
                    stdout=out,
                    stderr=err,
                    timeout=_LIMIT_S,
                    check=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                return "nothing"
            out.seek(0)
            err.seek(0)
            texts = out.read(_MOST_BYTES + 1), err.read(_MOST_BYTES + 1)
        if max(map(len, texts)) > _MOST_BYTES:
            return _UNKNOWN
        kind = status.kind(*texts)
        # Then there is no login, whatever else it says.
        return f"{kind}, and ends with {done.returncode}" if done.returncode else kind


# --- What the operator says ---------------------------------------------------------------


def stated(text: str) -> tuple[Harness, str]:
    """HARNESS=NAME OF THE PLAN. What is wrong is not repeated, because it may hold a login."""
    which, _, plan = text.partition("=")
    if which not in [*Harness] or not re.fullmatch(r"[A-Za-z][A-Za-z0-9 .+-]{0,29}", plan):
        msg = "--stated-plan takes HARNESS=PLAN, and the name of a plan has at most 30 characters"
        raise SandboxError(msg)
    if Harness(which) in _STATUS:
        msg = f"{which} says itself which login it has, so nobody can state its plan"
        raise SandboxError(msg)
    return Harness(which), plan


def refuse_unknown(which: Harness, plan: str) -> None:
    """``plan`` is what the operator stated for it, or empty."""
    if which not in _STATUS and not plan:
        msg = (
            f"{which} does not say which kind of login it has, and an arm runs on a coding plan "
            f"only. If it is one, say which: --stated-plan '{which}=NAME OF THE PLAN'"
        )
        raise SandboxError(msg)
