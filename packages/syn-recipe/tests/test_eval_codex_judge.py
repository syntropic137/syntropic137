"""Codex as a judge: the real judge command, and a fake ``codex`` that thinks like the fake ``claude``."""

from __future__ import annotations

import json
from pathlib import Path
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
    from test_eval_judge import World

pytestmark = pytest.mark.unit

# Under the name that its own file gives it.
world = claude_world

ASTRA = "codex:gpt-6.3-astra"
PRINTS = """
say("thread.started", thread_id=report.get("thread", "t"))
say("turn.started")
item("reasoning", text="hm")
for extra in report.get("before", []):
    print(json.dumps(extra) if isinstance(extra, dict) else extra)
last = {"text": json.dumps(answer) if said is None else said}
if "phase" in report:
    last["phase"] = report["phase"]
if report.get("answers", True):
    item("agent_message", **last)
for extra in report.get("after", []):
    print(json.dumps(extra))
places = keep(report.get("models", [model]), output_tokens=report.get("written", 1))
exec(report.get("then", ""))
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
own = Path(os.environ["CODEX_HOME"])
assert own.is_absolute() and list(own.iterdir()) == [own / "auth.json"], list(own.iterdir())
(control / "started.json").write_text(json.dumps([flags, sorted(off), settings]))
(control / "login").write_text((own / "auth.json").read_text())
"""
    install(tmp_path / "bin/codex", COMMON + given + thinks + PRINTS)
    (tmp_path / "home/.codex").mkdir(parents=True)
    (tmp_path / "home/.codex/auth.json").write_text("a login")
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
        "--ignore-user-config": True,
        "--ignore-rules": True,
        "--no-subagents": True,
        "--skip-git-repo-check": True,
    }
    assert {"shell_tool", "view_image", "apps", "plugins", "hooks"} <= {*off}
    assert "You have no tools" in settings.pop("instructions")
    assert settings == {
        "forced_login_method": "chatgpt",
        "approval_policy": "never",
        "web_search": "disabled",
        "project_doc_max_bytes": 0,
        "tools.update_plan.enabled": False,
        "tools.experimental_request_user_input.enabled": False,
        "skills.include_instructions": False,
        "include_environment_context": False,
        "include_permissions_instructions": False,
    }
    (call,) = judged.calls
    assert call["files"] == []
    assert "SOME_VARIABLE" not in call["env"]


def test_codex_is_not_told_who_wrote_it_or_how_it_ended(judged: World) -> None:
    judged.judge(ASTRA)
    (call,) = judged.calls
    told = (call["data"] + " ".join(call["argv"])).lower()
    for secret in ("zebra", "gemini", "antigravity", "google", "12.34", "4321", "resolved"):
        assert secret not in told, secret


ONE = "codex did not give exactly one final answer in exactly one turn"
STARTS, ENDS = "{'type': 'turn.started'}", "{'type': 'turn.completed'}"
SAID = "{'type': 'item.completed', 'item': {'type': 'agent_message', 'text': json.dumps(answer)}}"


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
        # A good answer, and then a turn without one.
        (f"report = {{'after': [{ENDS}, {STARTS}]}}", ONE),
        (f"report = {{'after': [{ENDS}]}}", ONE),
        # Two answers, also if they are the same.
        (
            f"report = {{'before': [{{**{SAID}, 'item': {{'type': 'agent_message', 'text': 'x'}}}}]}}",
            ONE,
        ),
        (f"report = {{'after': [{SAID}]}}", ONE),
        ("report = {'answers': False}", ONE),
        ("report = {'phase': 'partial_answer'}", ONE),
        ("report = {'phase': 'something_new'}", ONE),
        (f"report = {{'before': [{ENDS}], 'ends': False}}", ONE),
        # Which model it was.
        ("report = {'models': []}", "asked for gpt-6.3-astra, ran nobody knows"),
        ("report = {'models': ['gpt-5']}", "asked for gpt-6.3-astra, ran gpt-5"),
        ("report = {'models': [model, 'gpt-5']}", "ran gpt-5, gpt-6.3-astra"),
        # A session of the right model is there, but not the one that answered.
        ("report = {'thread': 'another'}", "nothing about the thread that answered"),
        ("report = {'thread': None}", "nothing about the thread that answered"),
        (
            "report = {'before': [{'type': 'thread.started', 'thread_id': 'another'}]}",
            "nothing about the thread that answered",
        ),
        (
            "report = {'then': \"(places / 'rollout-0.jsonl').open('a').write('x')\"}",
            "wrote down about the session cannot be read",
        ),
        (
            "report = {'then': \"(places / 'rollout-9.jsonl').symlink_to('rollout-0.jsonl')\"}",
            "wrote down about the session cannot be read",
        ),
        (
            "report = {'then': \"(places / 'rollout-0.jsonl').open('a').write('{}\\\\n')\"}",
            "cannot be read",
        ),
        (
            "report = {'then': \"(places / 'rollout-9.jsonl').write_text(json.dumps("
            "{'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant'}}))\"}",
            "wrote down about the session cannot be read",
        ),
        # Only another thread wrote something.
        (
            "report = {'models': [model, model], 'then': \"file = places / 'rollout-0.jsonl'\\n"
            "file.write_text(''.join(file.read_text().splitlines(True)[:2]))\"}",
            "wrote anything in that thread",
        ),
        ("report = {'before': ['{}']}", "not one of its events"),
        ("report = {'written': 0}", "wrote down about the session cannot be read"),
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


@pytest.mark.parametrize(
    "report",
    [
        "{'phase': 'final_answer'}",
        "{'phase': None}",
        "{'before': [{'type': 'item.completed', 'item': "
        "{'type': 'agent_message', 'text': 'Let me see.', 'phase': 'commentary'}}]}",
    ],
)
def test_talk_before_the_final_answer_is_no_second_answer(judged: World, report: str) -> None:
    judged.think(f"report = {report}")
    judged.judge(ASTRA)
    assert all(kept.answer for kept in judged.kept.values())
    # And the page does not promise more than Codex says.
    assert "The provider confirms none" in judged.shown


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


def test_codex_gets_a_home_of_its_own_with_the_login_alone(judged: World) -> None:
    own = judged.root / "home/.codex"
    (own / "AGENTS.md").write_text("Be kind to zebra.")
    judged.judge(ASTRA)
    (call,) = judged.calls
    places = {call["env"]["HOME"], call["env"]["CODEX_HOME"]}
    # The fake refuses to work if anything but the login is in it.
    assert str(judged.root / "home") not in places
    assert (judged.root / "control/login").read_text() == "a login"
    # It held the submission, and is gone.
    assert not any(Path(place).exists() for place in places)
    assert sorted(path.name for path in own.iterdir()) == ["AGENTS.md", "auth.json"]


@pytest.mark.parametrize(
    ("does", "left"),
    [
        # What storage.rs and storage_file.rs in Codex's login do with another kind of login.
        ("(own / 'auth.json').unlink()", "a login"),
        # And with one that is renewed.
        ("(own / 'auth.json').resolve().write_text('a new login')", "a new login"),
    ],
)
def test_a_refused_login_stays_and_a_renewed_one_is_kept(
    judged: World, does: str, left: str
) -> None:
    judged.think(does)
    judged.judge(ASTRA)
    assert (judged.root / "home/.codex/auth.json").read_text() == left


@pytest.mark.parametrize(
    "status",
    [
        "API key configured - sk-abc***def",
        "Logged in using Amazon Bedrock API key",
        "Not logged in",
    ],
)
def test_codex_on_another_login_is_not_asked(judged: World, status: str) -> None:
    (judged.root / "bin/codex-login").write_text(status)
    with pytest.raises(JudgeRefusedError, match="something else than the login of a plan") as said:
        judged.judge(ASTRA)
    assert "sk-abc" not in str(said.value)
    assert not judged.calls


def test_a_login_of_codex_that_changes_is_no_judgement(judged: World) -> None:
    # Before the first request, before the session, and after it.
    kinds = ("Logged in using ChatGPT", "Logged in using ChatGPT", "Logged in using access token")
    (judged.root / "bin/codex-login").write_text("\n".join(kinds))
    # The next try finds one login before and after.
    assert judged.judge(ASTRA)
    (kept,) = judged.kept.values()
    assert (kept.tries, len(judged.calls)) == (2, 2)


def test_codex_without_a_login_is_not_asked(judged: World) -> None:
    (judged.root / "home/.codex/auth.json").unlink()
    with pytest.raises(
        JudgeRefusedError, match=r"codex is not logged in: there is no .*auth\.json"
    ):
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
        judge_clis._claude_answer(b"{}", "m", judged.root)
