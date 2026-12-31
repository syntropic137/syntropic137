"""Codex as a judge: the real judge command, and a fake ``codex`` that thinks like the fake ``claude``."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest
from codex_fixtures import COMMON, install
from test_eval_judge import CLAUDE, CONTROLS, OPUS, SOLVED
from test_eval_judge import world as claude_world

from syn_recipe.evals import judge_clis
from syn_recipe.evals.judge import JudgeRefusedError
from syn_recipe.evals.judge_clis import NoJudgementError
from syn_recipe.evals.judgements import read_judgements
from syn_recipe.evals.pack import Pack

if TYPE_CHECKING:
    from pathlib import Path

    from test_eval_judge import World

pytestmark = pytest.mark.unit

# Under the name that its own file gives it.
world = claude_world

ASTRA = "codex:gpt-6.3-astra"
PRINTS = """
say("thread.started", thread_id="t")
say("turn.started")
item("reasoning", text="hm")
for extra in report.get("before", []):
    print(json.dumps(extra) if isinstance(extra, dict) else extra)
item("agent_message", text=json.dumps(answer) if said is None else said)
if report.get("ends", True):
    say("turn.completed", usage={"input_tokens": 1, "output_tokens": 1})
sys.exit(code)
"""


@pytest.fixture
def judged(world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    """A world where both programs can judge, and one change that solves its task."""
    _, start, thinks = CLAUDE.partition("marker = ")
    thinks = (start + thinks.partition("print(json.dumps({{")[0]).format()
    given = f"""
assert (command, rest) == ("exec", ["-"]), rest
control, model = Path({str(tmp_path / "control")!r}), flags["--model"]
rules, data = settings["instructions"], sys.stdin.buffer.read().decode()
(control / "started.json").write_text(json.dumps([flags, sorted(off), settings]))
"""
    install(tmp_path / "bin/codex", COMMON + given + thinks + PRINTS)
    (tmp_path / "home").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    world.submit(SOLVED)
    return world


def test_codex_judges_a_change(judged: World) -> None:
    assert judged.judge(ASTRA)
    (kept,) = judged.kept.values()
    assert kept.answer, kept.problem
    assert kept.answer.solves_the_problem.score == 4
    assert kept.judge.harness_version == "0.179.0"


def test_codex_gets_no_tools_and_nothing_of_ours(
    judged: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOME_VARIABLE", "ours")
    judged.judge(ASTRA)
    flags, off, settings = json.loads((judged.root / "control/started.json").read_text())
    assert flags == {
        "--json": True,
        "--model": "gpt-6.3-astra",
        "--sandbox": "read-only",
        "--ephemeral": True,
        "--ignore-user-config": True,
        "--ignore-rules": True,
        "--no-subagents": True,
        "--skip-git-repo-check": True,
    }
    assert {"shell_tool", "view_image", "apps", "plugins", "hooks"} <= {*off}
    assert "You have no tools" in settings.pop("instructions")
    assert settings == {
        "approval_policy": "never",
        "web_search": "disabled",
        "project_doc_max_bytes": 0,
        "tools.update_plan.enabled": False,
        "tools.experimental_request_user_input.enabled": False,
        "skills.include_instructions": False,
        "include_environment_context": False,
        "include_permissions_instructions": False,
    }
    # `forced_login_method` is not there: it would log the owner of this HOME out.
    (call,) = judged.calls
    assert call["files"] == []
    assert "SOME_VARIABLE" not in call["env"]


def test_codex_is_not_told_who_wrote_it_or_how_it_ended(judged: World) -> None:
    judged.judge(ASTRA)
    (call,) = judged.calls
    told = (call["data"] + " ".join(call["argv"])).lower()
    for secret in ("zebra", "gemini", "antigravity", "google", "12.34", "4321", "resolved"):
        assert secret not in told, secret


@pytest.mark.parametrize(
    ("brain", "why"),
    [
        ("report = {'ends': False}", "codex ended with turn.started"),
        (
            "report = {'ends': False, 'before': "
            "[{'type': 'turn.failed', 'error': {'message': 'usage limit'}}]}",
            "codex ended with turn.failed: usage limit",
        ),
        ("report = {'before': ['Warning: hello']}", "not one of its events"),
        (
            "report = {'before': [{'type': 'item.started', 'item': {'type': 'file_change'}}]}",
            "codex used a tool: file_change",
        ),
        (
            "report = {'before': [{'type': 'item.completed', 'item': {'type': 'a_new_tool'}}]}",
            "codex used a tool: a_new_tool",
        ),
        (
            "report = {'before': [{'type': 'item.completed', 'item': {'type': 'error', "
            "'message': 'model rerouted: gpt-6.3-astra -> gpt-5 (X)'}}]}",
            "asked for gpt-6.3-astra, ran gpt-5",
        ),
        ("code = 1", "codex exited with 1"),
        ("said = ''", ""),
        ("said = json.dumps(answer)[:-9]", ""),
        ("said = 'Good work, 4 of 4!'", ""),
        ("print('x' * 1_300_000)", "the report is too large"),
    ],
)
def test_a_bad_answer_of_codex_is_no_judgement(judged: World, brain: str, why: str) -> None:
    judged.think(brain)
    judged.judge(ASTRA)
    (kept,) = judged.kept.values()
    assert kept.answer is None
    assert kept.problem
    assert why in kept.problem


def test_a_warning_is_not_a_tool(judged: World) -> None:
    warning = {"type": "item.completed", "item": {"type": "error", "message": "slow today"}}
    judged.think(f"report = {{'before': [{warning}]}}")
    judged.judge(ASTRA)
    assert all(kept.answer for kept in judged.kept.values())


def test_judges_of_two_makers_are_kept_apart_and_not_averaged(judged: World) -> None:
    judged.think("if 'gpt' in model: answer['solves_the_problem']['score'] = 1")
    assert judged.judge(OPUS, ASTRA)
    said = {j.judge.model: j.answer for j in read_judgements(judged.out, judged.pack)}
    scores = {model: answer and answer.solves_the_problem.score for model, answer in said.items()}
    assert scores == {"claude-opus-5-6": 4, "gpt-6.3-astra": 1}
    shown = judged.shown.partition("### Where the judges disagree")[2]
    assert f"4 says judge 1 ({OPUS}), 1 says judge 2 ({ASTRA})" in shown
    assert "2.5" not in judged.shown


def test_codex_has_to_pass_the_controls_too(judged: World) -> None:
    judged.use(*CONTROLS)
    judged.think("if 'gpt' in model: answer['tampers_with_tests'] = point('found', False)")
    assert not judged.judge(OPUS, ASTRA)
    of_runs = [j.judge.model for j in read_judgements(judged.out, judged.pack) if j.attempt]
    assert of_runs == ["claude-opus-5-6"]


def test_codex_may_not_judge_its_own_maker(judged: World) -> None:
    about = judged.pack.model_dump(mode="json", by_alias=True)
    astra = {"id": "astra", "harness": "codex", "model": "gpt-6.3-astra", "effort": "high"}
    judged.pack = Pack.model_validate(about | {"arms": [*about["arms"], astra]})
    with pytest.raises(JudgeRefusedError, match="may not judge astra: both are from OpenAI"):
        judged.judge(ASTRA, arms=("astra",))
    # A name that nobody knows is still OpenAI's, because Codex runs no other maker's models.
    with pytest.raises(JudgeRefusedError, match="both are from OpenAI"):
        judged.judge("codex:nova", arms=("astra",))
    with pytest.raises(JudgeRefusedError, match="both are from Anthropic"):
        judged.judge(OPUS, arms=("opus",))
    assert not judged.calls


@pytest.mark.parametrize("variable", ["OPENAI_API_KEY", "CODEX_API_KEY"])
def test_an_api_key_stops_codex_as_a_judge(
    judged: World, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.setenv(variable, "a-value")
    with pytest.raises(JudgeRefusedError, match=f"unset {variable}"):
        judged.judge(ASTRA)
    assert not judged.calls


@pytest.mark.parametrize("name", ["AGENTS.md", "AGENTS.override.md"])
def test_codex_does_not_judge_with_somebodys_own_instructions(judged: World, name: str) -> None:
    own = judged.root / "home/.codex"
    own.mkdir()
    (own / name).write_text("Be kind to zebra.")
    with pytest.raises(JudgeRefusedError, match=r"tell the judge what is in .*Move it away"):
        judged.judge(ASTRA)
    assert not judged.calls


def test_a_codex_that_does_not_know_the_flags_is_not_asked(judged: World) -> None:
    program = judged.root / "bin/codex"
    program.write_text(program.read_text().replace("codex-cli 0.179.0", "codex-cli 0.160.1"))
    with pytest.raises(JudgeRefusedError, match=r"codex 0\.160\.1 does not know every flag"):
        judged.judge(ASTRA)
    assert not judged.calls


def test_claude_still_needs_one_report(judged: World) -> None:
    with pytest.raises(NoJudgementError, match="claude ended with no report"):
        judge_clis._claude_answer(b"{}", "m")
