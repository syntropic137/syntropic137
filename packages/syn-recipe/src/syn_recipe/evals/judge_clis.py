"""The programs that can judge: how each is started without tools, and how its answer is read."""

from __future__ import annotations

import contextlib
import io
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness
from syn_recipe.evals import claude_models, codex_events, codex_flags, harness, homes, logins
from syn_recipe.evals.broker import clean
from syn_recipe.runtime.hook_dispatch import as_object, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping
    from typing import Self


class NoJudgementError(Exception):
    """The message says why, the kind of problem first. It is never turned into a score."""


class JudgeRefusedError(RuntimeError):
    """This judge may not go on with these runs."""

    @classmethod
    def after(cls, err: BaseException, message: str) -> Self:
        """In place of ``err``, with everything that was noted beside it."""
        made = cls(message)
        for note in getattr(err, "__notes__", ()):
            made.add_note(note)
        return made


# What a judge's program gets besides its login. Every other variable stays here.
VARIABLES = ("PATH", "USER", "LANG", "LC_ALL", "TZ")


def _any_version(_: str) -> str:
    return ""


@dataclass(frozen=True)
class Cli:
    # The model, and the instructions. What it has to judge comes on stdin.
    argv: Callable[[str, str], list[str]]
    # All that it printed, the model that had to answer, and its throwaway home. Raises HookFailure
    # if it is no report.
    answer: Callable[[bytes, str, Path], str]
    # Brings the login into the throwaway home, or says which variables hold it or lead there.
    settle: Callable[[Path], Mapping[str, str]]
    # Why this version may not judge on this machine, or empty.
    objection: Callable[[str], str] = _any_version


# --- Claude Code ------------------------------------------------------------------------


def _claude_argv(model: str, instructions: str) -> list[str]:
    return [
        *("--print", "--output-format", "json", "--model", model),
        *("--system-prompt", instructions),
        # No tools: none of its own, none from a server, a browser or a skill.
        *("--tools", "", "--strict-mcp-config", "--no-chrome", "--disable-slash-commands"),
        # Nothing from the machine, whose settings could also name an API key.
        *("--safe-mode", "--setting-sources", "", "--no-session-persistence"),
    ]


def _claude_login(_: Path) -> Mapping[str, str]:
    token = os.environ.get(logins.PLAN_TOKEN)
    return {logins.PLAN_TOKEN: token} if token else {}


def _claude_answer(raw: bytes, model: str, _: Path) -> str:
    report = parse_object(raw, "the report")
    said, ended = as_text(report.get("result")), as_text(report.get("subtype"))
    if ended != "success" or report.get("is_error") is not False:
        raise NoJudgementError(f"claude ended with {ended or 'no report'}: {clean(said, ())}")
    # A small helper is normal. The rule is the one for an arm.
    models = as_object(report.get("modelUsage"))
    if not claude_models.is_from(model, models, as_object(report.get("usage"))):
        ran = ", ".join(models) or "nobody knows"
        raise NoJudgementError(f"asked for {model}, which did not write most of it; ran {ran}")
    return said


# --- Codex --------------------------------------------------------------------------------


def _codex_answer(raw: bytes, model: str, home: Path) -> str:
    said = codex_events.printed(io.BytesIO(raw))
    if said.unreadable or said.cut:
        raise NoJudgementError("codex printed something that is not one of its events")
    if said.rerouted:
        raise NoJudgementError(f"asked for {model}, ran {', '.join(sorted(said.rerouted))}")
    # Some tools cannot be switched off. An answer after one is not only about what it was shown.
    if said.did:
        raise NoJudgementError(f"codex used a tool: {', '.join(sorted(said.did))}")
    if not said.is_complete:
        raise NoJudgementError(f"codex ended with {said.end}: {clean(said.failure, ())}")
    if not said.has_one_answer:
        raise NoJudgementError("codex did not give exactly one final answer in exactly one turn")
    _check_codex_model(model, home, said.thread)
    return said.answer


def _check_codex_model(model: str, home: Path, thread: str) -> None:
    """What it prints does not name the model, but what it writes down about the session does."""
    try:
        kept = codex_events.kept(home)
    except codex_events.TooLargeError as err:
        raise NoJudgementError(f"codex left too much to read: {err}") from err
    if kept.unreadable or kept.cut:
        raise NoJudgementError("some of what codex wrote down about the session cannot be read")
    if kept.models != {model}:
        ran = ", ".join(sorted(kept.models)) or "nobody knows"
        raise NoJudgementError(f"asked for {model}, ran {ran}")
    mine = kept.threads.get(thread)
    if mine is None:
        raise NoJudgementError("codex wrote down nothing about the thread that answered")
    if not mine.written:
        raise NoJudgementError(f"nothing says that {model} wrote anything in that thread")


def _codex_file() -> Path:
    return Path(os.environ.get("HOME", "/")) / ".codex/auth.json"


def _codex_objection(version: str) -> str:
    if why := codex_flags.too_old(version):
        return why
    login = _codex_file()
    # It is not looked into. Codex itself says which kind it is, see `logins`.
    return "" if login.is_file() else f"codex is not logged in: there is no {login}"


def _codex_login(home: Path) -> Mapping[str, str]:
    """Nothing of the user's own but the login, so no AGENTS.md, settings or skills.

    A link and not a copy, because renewing a login ends the old one. Codex follows a link when it
    writes a renewed login, and removes only the link when it refuses one: ``storage_file.rs`` and
    ``storage.rs`` in ``login/src/auth``.
    """
    (home / "auth.json").symlink_to(_codex_file().resolve())
    return {"CODEX_HOME": str(home)}


# The one place that says who can judge. Claude Code's flags are from its own --help, 2.1.358, and
# those of Codex from its source, see `codex_flags`. Antigravity is missing because `agy --help`
# (1.6.5) names no switch that takes the tools away.
CLIS: dict[Harness, Cli] = {
    Harness.CLAUDE: Cli(_claude_argv, _claude_answer, _claude_login),
    Harness.CODEX: Cli(codex_flags.for_a_judge, _codex_answer, _codex_login, _codex_objection),
}


@dataclass(frozen=True)
class Place:
    """Where one answer is made, and where its login is asked before and after."""

    home: Path
    # Empty, and not the home, because a program could look for instructions where it starts.
    work: Path
    env: dict[str, str]
    login: logins.Login


@contextlib.contextmanager
def place(which: Harness) -> Iterator[Place]:
    """Raises JudgeRefusedError if its home cannot be removed: another try would leave another."""
    root = Path(tempfile.mkdtemp())
    try:
        home, work = root / "home", root / "work"
        home.mkdir()
        work.mkdir()
        env = {name: os.environ[name] for name in VARIABLES if name in os.environ}
        env |= {"HOME": str(home)} | dict(CLIS[which].settle(home))
        argv = logins.command(which, str(harness.program(which)))
        yield Place(home, work, env, logins.Login(which, argv, env, work))
    except BaseException as err:
        left = homes.remove(root)
        if left and isinstance(err, NoJudgementError):
            raise JudgeRefusedError.after(err, f"{err}; {left}") from err
        if left:
            err.add_note(left)
        raise
    if left := homes.remove(root):
        raise JudgeRefusedError(left)
