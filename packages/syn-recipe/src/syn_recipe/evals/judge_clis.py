"""The programs that can judge: how each is started without tools, and how its answer is read."""

from __future__ import annotations

import io
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from syn_recipe.capabilities import Harness
from syn_recipe.evals import codex_events, codex_flags
from syn_recipe.evals.broker import clean
from syn_recipe.evals.counts import count, is_count
from syn_recipe.runtime.hook_dispatch import as_object, as_text, parse_object

if TYPE_CHECKING:
    from collections.abc import Callable

    from syn_recipe.runtime.hook_dispatch import JsonValue


class NoJudgementError(Exception):
    """The message says why, the kind of problem first. It is never turned into a score."""


def _nothing(_: str) -> str:
    return ""


@dataclass(frozen=True)
class Cli:
    # The model, and the instructions. What it has to judge comes on stdin.
    argv: Callable[[str, str], list[str]]
    # All that it printed, and the model that had to answer. Raises HookFailure if it is no report.
    answer: Callable[[bytes, str], str]
    # Why this version may not judge on this machine, or empty.
    objection: Callable[[str], str] = _nothing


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


def _written(used: JsonValue) -> int:
    said = as_object(used).get("outputTokens")
    if not is_count(said):
        raise NoJudgementError("claude does not say how much each model wrote")
    return count(said)


def _claude_answer(raw: bytes, model: str) -> str:
    report = parse_object(raw, "the report")
    said, ended = as_text(report.get("result")), as_text(report.get("subtype"))
    if ended != "success" or report.get("is_error") is not False:
        raise NoJudgementError(f"claude ended with {ended or 'no report'}: {clean(said, ())}")
    written = {name: _written(used) for name, used in as_object(report.get("modelUsage")).items()}
    # A small helper is normal. The answer itself has to be from the judge, who wrote something.
    others = max((n for name, n in written.items() if name != model), default=0)
    if written.get(model, 0) <= others:
        raise NoJudgementError(f"asked for {model}, ran {', '.join(written) or 'nobody knows'}")
    return said


# --- Codex --------------------------------------------------------------------------------


def _codex_answer(raw: bytes, model: str) -> str:
    said = codex_events.printed(io.BytesIO(raw))
    if said.unreadable:
        raise NoJudgementError("codex printed something that is not one of its events")
    if said.rerouted:
        raise NoJudgementError(f"asked for {model}, ran {', '.join(sorted(said.rerouted))}")
    # Some tools cannot be switched off. An answer after one is not only about what it was shown.
    if said.did:
        raise NoJudgementError(f"codex used a tool: {', '.join(sorted(said.did))}")
    if not said.is_complete:
        raise NoJudgementError(f"codex ended with {said.end}: {clean(said.failure, ())}")
    return said.answer


def _codex_objection(version: str) -> str:
    if why := codex_flags.too_old(version):
        return why
    # They are given to the model, and no flag prevents it.
    own = Path(os.environ.get("HOME", "/")) / ".codex"
    found = [
        str(own / name) for name in ("AGENTS.md", "AGENTS.override.md") if (own / name).exists()
    ]
    if not found:
        return ""
    return (
        f"codex would also tell the judge what is in {' and '.join(found)}, and no flag prevents "
        "that. Move it away until the judge is done, or name another judge"
    )


# The one place that says who can judge. Claude Code's flags are from its own --help, 2.1.358, and
# those of Codex from its source, see `codex_flags`. Antigravity is missing because `agy --help`
# (1.6.5) names no switch that takes the tools away.
CLIS: dict[Harness, Cli] = {
    Harness.CLAUDE: Cli(_claude_argv, _claude_answer),
    Harness.CODEX: Cli(codex_flags.for_a_judge, _codex_answer, _codex_objection),
}
