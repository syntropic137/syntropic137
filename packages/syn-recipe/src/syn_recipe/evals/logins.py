"""Whether a program is logged in with a coding plan. The program is asked, never its files."""

from __future__ import annotations

import contextlib
import subprocess
import tempfile
from dataclasses import dataclass
from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness
from syn_recipe.evals import codex_flags
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.runtime.hook_dispatch import HookFailure, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping
    from pathlib import Path

PLAN_TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"
_LIMIT_S = 60
_MOST_BYTES = 64 * 1024
_UNKNOWN = "nothing that is known here"


class NoPlanError(Exception):
    """It is not known to be the login of a plan. The message shows no more than its kind."""


# --- What the programs say ----------------------------------------------------------------

# Of `claude setup-token`. A login in a file or a keychain is not in the empty home.
_CLAUDE_PLAN = "oauth_token"
_CLAUDE_OTHERS = ("none", "claude.ai", "api_key", "api_key_helper", "third_party")


def _claude_kind(out: bytes, _: bytes) -> str:
    """``authMethod`` is in code.claude.com/docs/en/cli-reference, ``loggedIn`` in 2.1.358 itself."""
    try:
        said = parse_object(out, "the status")
    except HookFailure:
        return "nothing that can be read"
    kind = as_text(said.get("authMethod"))
    if kind not in (_CLAUDE_PLAN, *_CLAUDE_OTHERS):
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
    Harness.CLAUDE: _Status(("auth", "status"), _claude_kind, (_CLAUDE_PLAN,)),
    Harness.CODEX: _Status(codex_flags.for_the_login(), _codex_kind, _CODEX_PLANS),
}


# --- Around a session ---------------------------------------------------------------------


def refuse_unusable(which: Harness) -> None:
    if which not in _STATUS:
        msg = (
            f"{which} cannot run yet: nobody has found out how its official program logs in to a "
            "coding plan in an empty Linux home, without a system keyring and without the login "
            "passing through this software"
        )
        raise SandboxError(msg)


def command(which: Harness, program: str) -> list[str]:
    return [program, *_STATUS[which].argv]


@dataclass(frozen=True)
class Login:
    """That of one session. ``argv`` is `command`, started just as and where the session is."""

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
        is_plan = kind != "oauth_token" or bool(self.env.get(PLAN_TOKEN))
        if kind in status.plans and is_plan:
            return kind
        msg = (
            f"{self.which} has to be logged in with a coding plan, and its "
            f"`{' '.join(status.argv[:2])}` says: {kind}"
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
        """A program that is only slow gets one more try. An answer is an answer."""
        for _ in range(2):
            with contextlib.suppress(subprocess.TimeoutExpired):
                return self._asked(status)
        return "nothing"

    def _asked(self, status: _Status) -> str:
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
            except OSError:
                return "nothing"
            out.seek(0)
            err.seek(0)
            texts = out.read(_MOST_BYTES + 1), err.read(_MOST_BYTES + 1)
        if max(map(len, texts)) > _MOST_BYTES:
            return _UNKNOWN
        kind = status.kind(*texts)
        # Then there is no login, whatever else it says.
        return f"{kind}, and ends with {done.returncode}" if done.returncode else kind
