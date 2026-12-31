"""The agy argv and stdin. Shapes checked against the real CLI on 2026-12-28."""

from __future__ import annotations

import json

import pytest

from syn_api._antigravity_command import antigravity_stdin, build_antigravity_command
from syn_domain.contexts.orchestration import ProviderNotOfferedError
from syn_domain.contexts.orchestration._shared.offered_providers import NOT_OFFERED_YET
from syn_shared.agents import AgentProvider

pytestmark = pytest.mark.unit


def test_behind_the_gate_there_is_no_argv() -> None:
    with pytest.raises(ProviderNotOfferedError, match="'p'"):
        build_antigravity_command("gemini-4-neon-high", phase_id="p")


def test_the_argv_selects_json_both_ways_and_names_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(NOT_OFFERED_YET, AgentProvider.ANTIGRAVITY)
    argv = build_antigravity_command("gemini-4-neon-high", phase_id="p")
    assert argv[0] == "agy"
    # agy refuses stream-json input unless the output is stream-json too.
    assert argv[argv.index("--input-format") + 1] == "stream-json"
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--model") + 1] == "gemini-4-neon-high"


@pytest.mark.parametrize(
    "prompt", ["plain", 'quotes " and \\', "two\nlines", "é \u2028 x", "/model"]
)
def test_the_prompt_is_one_json_line_that_reads_back_unchanged(prompt: str) -> None:
    line = antigravity_stdin(prompt)
    assert line.endswith("\n")
    assert len(line.splitlines()) == 1
    assert json.loads(line) == {"event": "user", "message": {"content": prompt}}
