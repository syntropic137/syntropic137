"""Whole trials with a Codex arm: the real runner, hooks and broker, and a fake ``codex``."""

from __future__ import annotations

import io
import json
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from codex_fixtures import ARM, install
from recipe_fixtures import AssumeProven
from test_eval_trial import BUILD, SOLVE, let_go
from test_eval_trial import runner as claude_runner

from syn_recipe.adapters import ADAPTERS
from syn_recipe.bundle import LaunchRefusedError
from syn_recipe.capabilities import Harness
from syn_recipe.evals import codex_arm, codex_events, codex_flags, harness
from syn_recipe.evals.__main__ import main
from syn_recipe.evals.codex_events import TooLargeError
from syn_recipe.evals.differences import DIFFERENCES
from syn_recipe.evals.pack import Arm, Outcome, Pack, Row
from syn_recipe.evals.runner import read_rows
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.evals.scorecard import render

if TYPE_CHECKING:
    from syn_recipe.evals.runner import Runner
    from syn_recipe.runtime.hook_dispatch import JsonObject, JsonValue

pytestmark = pytest.mark.unit

# Under the name that its own file gives it.
runner = claude_runner

MODEL = "gpt-6.3-astra"
CODEX: JsonObject = {"id": "astra", "harness": "codex", "model": MODEL, "effort": "xhigh"}


@dataclass(frozen=True)
class Trial:
    """The experiment of the other tests, with a Codex arm beside the one of Claude Code."""

    runner: Runner
    root: Path
    monkeypatch: pytest.MonkeyPatch

    @property
    def arm(self) -> Arm:
        return self.runner.pack.arms[1]

    def run(self, agent: str = SOLVE, **report: object) -> Row:
        self.monkeypatch.setenv("AGENT", agent)
        self.monkeypatch.setenv("REPORT", json.dumps(report))
        return self.runner.run_trial(self.runner.pack.tasks[0], self.arm, 1)

    def with_login(self) -> Trial:
        login = self.root / "auth.json"
        login.write_text("a login")
        assert self.runner.host
        host = replace(self.runner.host, codex_login=login)
        return replace(self, runner=replace(self.runner, host=host))

    @property
    def seen(self) -> JsonObject:
        return json.loads((self.root / "control/seen.json").read_text())

    @property
    def was_started(self) -> bool:
        return (self.root / "control/seen.json").exists()


@pytest.fixture
def unproven(runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Trial:
    install(tmp_path / "bin/codex", ARM)
    about = runner.pack.model_dump(mode="json", by_alias=True)
    about["protocol"]["cost_limit_usd"] = None
    about["arms"] = [about["arms"][0], CODEX]
    return Trial(replace(runner, pack=Pack.model_validate(about)), tmp_path, monkeypatch)


@pytest.fixture
def trial(unproven: Trial) -> Trial:
    """As it will be once the conformance probe saw Codex keep to the hooks."""
    proven = AssumeProven(ADAPTERS[Harness.CODEX])
    unproven.monkeypatch.setitem(ADAPTERS, Harness.CODEX, proven)
    return unproven


# --- The same deal ------------------------------------------------------------------------


def test_a_codex_arm_is_graded_like_the_others(trial: Trial) -> None:
    check = "assert build().returncode == 0, build().stdout"
    row = trial.run(f"{BUILD}\n{SOLVE}\n{check}")
    assert row.outcome is Outcome.RESOLVED, row.detail
    assert row.quality.build_jobs
    assert row.quality.grading_jobs
    assert row.gates_done
    assert row.effective.harness_version == "0.179.0"
    assert row.effective.observed_models == (MODEL,)
    assert row.effective.effort == "xhigh"
    # 100 with the cache, which the other arms count apart.
    used = row.usage
    assert (used.input_tokens, used.cache_read_tokens, used.cache_write_tokens) == (30, 60, 10)
    assert (used.output_tokens, used.cost_usd) == (7, None)
    assert read_rows(trial.runner.out) == [row]


def test_how_codex_is_started(trial: Trial) -> None:
    trial.run()
    seen = trial.seen
    assert seen["flags"] == {
        "--json": True,
        "--model": MODEL,
        "--ignore-user-config": True,
        "--ignore-rules": True,
        "--no-subagents": True,
        "--dangerously-bypass-hook-trust": True,
    }
    assert seen["off"] == ["apps", "plugins"]
    assert seen["settings"] == {
        "sandbox_mode": "workspace-write",
        "sandbox_workspace_write.network_access": True,
        "approval_policy": "never",
        "forced_login_method": "chatgpt",
        "web_search": "disabled",
        "project_doc_max_bytes": 32768,
        "model_reasoning_effort": "xhigh",
    }


def test_a_prompt_that_looks_like_a_flag_is_a_prompt() -> None:
    argv = codex_flags.for_an_arm("m", "low", "--yes do it", ("--dangerously-bypass-hook-trust",))
    assert argv[-2:] == ["--", "--yes do it"]


def test_the_hooks_are_where_codex_looks_and_read_only(trial: Trial) -> None:
    shown: list[tuple[Path, ...]] = []
    assert trial.runner.host
    kind = type(trial.runner.host.sandbox)
    wrap = kind.wrap

    def watched(self: object, argv: list[str], view: object) -> list[str]:
        shown.append(view.read_only)
        return wrap(self, argv, view)

    trial.monkeypatch.setattr(kind, "wrap", watched)
    trial.run()
    (bundle,) = (trial.runner.out / "trials").glob("*/bundle")
    env = trial.seen["env"]
    assert isinstance(env, dict)
    home = Path(env["HOME"])
    assert home.parent == trial.runner.out / "session-homes"
    assert env["CODEX_HOME"] == str(home / ".codex")
    assert trial.seen["hooks"] == (bundle / "codex-home/hooks.json").read_text()
    # Of the check and of the session.
    assert sum(home / ".codex/hooks.json" in paths for paths in shown) >= 2


def test_an_agent_that_changes_its_hooks_has_broken_a_rule(trial: Trial) -> None:
    row = trial.run(f"{SOLVE}\n(own / 'hooks.json').write_text('{{}}')")
    assert any("hooks.json changed since it was compiled" in rule for rule in row.rules_broken)
    assert row.outcome is not Outcome.RESOLVED


# --- What Codex cannot be trusted with is refused, before anything is paid ------------------


def run_main(trial: Trial, *more: str) -> str:
    about = trial.runner.pack.model_dump(mode="json", by_alias=True)
    (trial.root / "pack.yaml").write_text(json.dumps(about))
    places = ("--recipe", str(trial.runner.recipe.root), "--clone", str(trial.runner.clone))
    line = [
        "evals",
        "run",
        str(trial.root / "pack.yaml"),
        *places,
        "--out",
        str(trial.runner.out),
        *more,
    ]
    trial.monkeypatch.setattr(sys, "argv", line)
    with let_go(trial.runner.lock), pytest.raises(SystemExit) as ended:
        main()
    return str(ended.value.code)


def test_antigravity_is_refused_before_any_session(trial: Trial) -> None:
    about = trial.runner.pack.model_dump(mode="json", by_alias=True)
    about["arms"] = [*about["arms"], {"id": "gem", "harness": "antigravity", "model": "gemini-x"}]
    gem = replace(trial, runner=replace(trial.runner, pack=Pack.model_validate(about)))
    assert "antigravity cannot run yet: nobody has found out how" in run_main(gem)
    assert not (gem.runner.out / "trials").exists()
    # Whoever starts it, and before its program is looked for.
    install(trial.root / "bin/agy", f"open({str(trial.root / 'asked')!r}, 'w')")
    with pytest.raises(SandboxError, match="cannot run yet"):
        gem.runner.run_trial(gem.runner.pack.tasks[0], gem.runner.pack.arms[2], 1)
    assert not (trial.root / "asked").exists()


def test_no_session_starts_while_the_hooks_of_codex_are_unproven(unproven: Trial) -> None:
    # Not even one of the other arm, which comes first.
    said = run_main(unproven)
    assert "not proven here" in said
    assert "The probe of Codex's hooks has to pass first" in said
    assert not (unproven.runner.out / "trials").exists()
    with pytest.raises(LaunchRefusedError, match="not proven here"):
        unproven.run()
    assert not unproven.was_started


@pytest.mark.parametrize("variable", ["CODEX_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"])
def test_an_api_key_stops_a_codex_arm(trial: Trial, variable: str) -> None:
    trial.monkeypatch.setenv(variable, "a-value")
    said = run_main(trial)
    assert f"unset {variable}" in said
    assert "a-value" not in said
    with pytest.raises(SandboxError, match=f"unset {variable}"):
        trial.run()
    assert not trial.was_started


@pytest.mark.parametrize("option", ["--agent-secret", "--agent-env"])
def test_no_arm_is_handed_an_api_key(trial: Trial, option: str) -> None:
    # Also if it is not set, and for an arm of Claude Code alone.
    said = run_main(trial, "--arm", trial.runner.pack.arms[0].id, option, "ANTHROPIC_API_KEY")
    assert "do not pass ANTHROPIC_API_KEY" in said
    assert not (trial.runner.out / "trials").exists()


@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_an_api_key_stops_an_arm_of_claude_code(trial: Trial, variable: str) -> None:
    trial.monkeypatch.setenv(variable, "a-value")
    first, task = trial.runner.pack.arms[0], trial.runner.pack.tasks[0]
    assert f"unset {variable}" in run_main(trial, "--arm", first.id)
    with pytest.raises(SandboxError, match=f"unset {variable}"):
        trial.runner.run_trial(task, first, 1)


KEEPS_ENV = "json.dump(dict(os.environ), open(os.environ['CONTROL'] + '/env', 'w'))"


def test_the_login_of_a_plan_is_taken(trial: Trial) -> None:
    trial.monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "of-a-plan")
    trial.monkeypatch.setenv("CODEX_ACCESS_TOKEN", "of-another")
    assert trial.runner.host
    names = (*trial.runner.host.pass_secrets, "CLAUDE_CODE_OAUTH_TOKEN", "CODEX_ACCESS_TOKEN")
    host = replace(trial.runner.host, pass_secrets=names)
    row = replace(trial, runner=replace(trial.runner, host=host)).run(f"{KEEPS_ENV}\n{SOLVE}")
    assert row.outcome is Outcome.RESOLVED, row.detail
    seen = json.loads((trial.root / "control/env").read_text())
    assert seen["CODEX_ACCESS_TOKEN"] == "of-another"


def test_a_codex_that_does_not_know_the_flags_is_refused(trial: Trial) -> None:
    program = trial.root / "bin/codex"
    program.write_text(program.read_text().replace("codex-cli 0.179.0", "codex-cli 0.160.1"))
    assert "codex 0.160.1 does not know every flag" in run_main(trial)
    assert not (trial.runner.out / "trials").exists()


@pytest.mark.parametrize("version", ["0.179.0-alpha.1", "0.178.9", "nightly-0.180.0", "1"])
def test_only_a_release_counts_as_a_version(version: str) -> None:
    assert bool(codex_flags.too_old(version)) is (version != "1")


def test_a_failing_sandbox_does_not_show_a_secret(trial: Trial) -> None:
    trial.monkeypatch.setenv("AN_ACCOUNT", "hunter-of-things")
    program = trial.root / "bin/codex"
    leak = 'sys.exit("no: " + os.environ["AN_ACCOUNT"] + " " + "x" * 290)'
    text = program.read_text()
    assert text.count('sys.exit("bwrap: No permissions to create new namespace")') == 1
    program.write_text(
        text.replace('sys.exit("bwrap: No permissions to create new namespace")', leak)
    )
    (trial.root / "control/no-sandbox").touch()
    assert trial.runner.host
    host = replace(trial.runner.host, pass_secrets=("AN_ACCOUNT",))
    with pytest.raises(SandboxError, match="does not reach") as stopped:
        replace(trial, runner=replace(trial.runner, host=host)).run()
    # Also not its end, which is what is left of it after the text is made shorter.
    assert "things" not in str(stopped.value)


def test_codex_without_its_own_sandbox_is_not_a_bad_model(trial: Trial) -> None:
    (trial.root / "control/no-sandbox").touch()
    with pytest.raises(SandboxError, match=r"does not reach the build broker here .*namespace"):
        trial.run()
    assert not trial.was_started
    # Nothing was paid, so nothing is in the way of the next try.
    (trial.root / "control/no-sandbox").unlink()
    assert trial.run().outcome is Outcome.RESOLVED


def test_only_codex_gets_its_login_and_the_home_is_otherwise_empty(trial: Trial) -> None:
    look = "[os.path.join(at, n) for at, _, names in os.walk(os.environ['HOME']) for n in names]"
    keep = f"open(os.environ['CONTROL'] + '/homes', 'a').write(json.dumps({look}) + '\\n')"
    mine = trial.with_login()
    rows = [
        mine.run(f"{keep}\n{SOLVE}"),
        mine.runner.run_trial(mine.runner.pack.tasks[0], mine.runner.pack.arms[0], 1),
    ]
    assert [row.outcome for row in rows] == [Outcome.RESOLVED] * 2
    codex, claude = map(json.loads, (trial.root / "control/homes").read_text().splitlines())
    own = [Path(name) for name in codex if "/sessions/" not in name]
    assert sorted(path.name for path in own) == ["auth.json", "hooks.json"]
    assert {path.parent.name for path in own} == {".codex"}
    assert claude == []


@pytest.mark.parametrize("kind", ["link", "directory", "nothing"])
def test_the_login_of_codex_is_a_regular_file(trial: Trial, kind: str) -> None:
    given = trial.root / "given"
    if kind == "link":
        given.symlink_to(trial.root / "bin/codex")
    elif kind == "directory":
        given.mkdir()
    assert "takes a regular file and no link" in run_main(trial, "--codex-login", str(given))
    assert not (trial.runner.out / "trials").exists()


# --- What a session was -----------------------------------------------------------------


def rerouted(model: str) -> JsonObject:
    said = f"model rerouted: {MODEL} -> {model} (HighRiskCyberActivity)"
    return {"type": "item.completed", "item": {"id": "i", "type": "error", "message": said}}


OF_ANOTHER_THREAD = "codex does not say which model ran in the thread that it printed"
UNREADABLE = "some of what codex left cannot be read, so nobody knows if another model ran"


@pytest.mark.parametrize(
    ("report", "why"),
    [
        ({"models": ["gpt-5"]}, f"asked for {MODEL}, ran gpt-5"),
        ({"models": [MODEL, "gpt-5"]}, f"asked for {MODEL}, ran gpt-5, {MODEL}"),
        ({"lines": [rerouted("gpt-5.2")]}, f"asked for {MODEL}, ran gpt-5.2, {MODEL}"),
        ({"models": []}, "codex does not say which model ran"),
        ({"thread": "another"}, OF_ANOTHER_THREAD),
        ({"thread": None}, OF_ANOTHER_THREAD),
        ({"lines": [{"type": "thread.started", "thread_id": "another"}]}, OF_ANOTHER_THREAD),
        ({"ends": False}, "codex ended with turn.started"),
        (
            {"ends": False, "lines": [{"type": "turn.failed", "error": {"message": "x"}}]},
            "codex ended with turn.failed",
        ),
        # A turn that has no model is as good as one of another.
        ({"models": [MODEL, None]}, UNREADABLE),
        ({"lines": ["{not json"]}, UNREADABLE),
        ({"lines": ["{}"]}, UNREADABLE),
        ({"lines": ['{"type": "model.changed"}']}, UNREADABLE),
        # A second turn that nobody finished.
        (
            {"ends": False, "lines": [{"type": "turn.completed"}, {"type": "turn.started"}]},
            "codex ended with turn.started",
        ),
    ],
)
def test_a_session_that_says_nothing_about_the_arm_is_invalid(
    trial: Trial, report: dict[str, object], why: str
) -> None:
    row = trial.run(**report)
    assert (row.outcome, row.detail) == (Outcome.INVALID, why)


def test_a_program_that_failed_is_invalid_whatever_it_printed(trial: Trial) -> None:
    trial.monkeypatch.setenv("AGENT_EXIT", "3")
    row = trial.run()
    assert (row.outcome, row.detail) == (Outcome.INVALID, "codex exited with 3")


@pytest.mark.parametrize(
    "agent",
    [
        "(kept / 'rollout-0.jsonl').open('a').write('no json\\n')",
        # Only a session that was stopped may end in the middle of a line.
        "(kept / 'rollout-0.jsonl').open('a').write('{\"type\": \"turn_con')",
        "(kept / 'rollout-0.jsonl').open('a').write('{}\\n')",
        # A second session, with an answer of nobody.
        "(kept / 'rollout-1.jsonl').write_text(json.dumps("
        "{'type': 'response_item', 'payload': {'type': 'message', 'role': 'assistant'}}) + '\\n')",
        "(kept / 'rollout-1.jsonl').symlink_to('rollout-0.jsonl')",
        "(kept / 'rollout-1.jsonl').mkdir()\n(kept / 'rollout-1.jsonl/a').symlink_to('/')",
        "(kept / 'rollout-1.jsonl.zst').touch()",
        "(kept / 'rollout-1.jsonl').touch(mode=0)",
        "(own / 'sessions/2027').mkdir(mode=0)",
        "(own / 'sessions').rename(own / 'other')\n(own / 'sessions').symlink_to(own / 'other')",
    ],
)
def test_a_session_file_that_cannot_be_read_makes_a_run_invalid(trial: Trial, agent: str) -> None:
    row = trial.run(f"{SOLVE}\n{agent}")
    assert (row.outcome, row.detail) == (Outcome.INVALID, UNREADABLE)
    # Also what the agent has closed, because a login could be in it.
    assert [p.name for p in trial.runner.out.glob("session-homes/*")] == [
        "made-by-syn-recipe-evals"
    ]


@pytest.mark.parametrize(
    ("left", "outcome"),
    [('{"type": "turn_con', Outcome.LIMIT), ('{"type": "turn_con\\n', Outcome.INVALID)],
)
def test_only_a_stopped_session_may_end_in_the_middle_of_a_line(
    trial: Trial, left: str, outcome: Outcome
) -> None:
    protocol = trial.runner.pack.protocol.model_copy(update={"wall_limit_s": 8})
    pack = trial.runner.pack.model_copy(update={"protocol": protocol})
    short = replace(trial, runner=replace(trial.runner, pack=pack))
    writes = f"file = (kept / 'rollout-0.jsonl').open('a')\nfile.write('{left}')\nfile.close()"
    row = short.run(f"{writes}\ntime.sleep(600)")
    assert row.outcome is outcome, row.detail


@pytest.mark.parametrize(
    ("models", "outcome"), [([MODEL], Outcome.LIMIT), (["gpt-5"], Outcome.INVALID)]
)
def test_the_clock_stops_codex_too(trial: Trial, models: list[str], outcome: Outcome) -> None:
    protocol = trial.runner.pack.protocol.model_copy(update={"wall_limit_s": 8})
    pack = trial.runner.pack.model_copy(update={"protocol": protocol})
    short = replace(trial, runner=replace(trial.runner, pack=pack))
    row = short.run("time.sleep(600)", models=models)
    assert row.outcome is outcome, row.detail
    # It never got to print its tokens, but it had written them down.
    assert row.usage.output_tokens == 7
    assert row.effective.login == "plan checked"


def session(thread: str | None = "t") -> JsonObject:
    return {"type": "thread.started", "thread_id": thread}


def talk(kind: str) -> JsonObject:
    return {"type": "item.completed", "item": {"id": "i", "type": kind}}


SPOKE: JsonObject = {"type": "turn.completed", "usage": {"output_tokens": 12}}


@pytest.mark.parametrize(
    ("prints", "kept", "why"),
    [
        # Stopped before anything was there, or before there was an answer.
        ((), {}, ""),
        ((session(),), {}, ""),
        ((session(), talk("error")), {}, ""),
        ((session(),), {"t": False}, ""),
        ((session(),), {"t": True}, ""),
        # Anything that only a model can have made.
        ((session(), talk("agent_message")), {}, "codex does not say which model ran"),
        ((session(), talk("reasoning")), {}, "codex does not say which model ran"),
        ((session(), talk("command_execution")), {}, "codex does not say which model ran"),
        ((session(), SPOKE), {}, "codex does not say which model ran"),
        ((session(), SPOKE), {"t": False}, "codex does not say which model ran"),
        ((session(), SPOKE), {"t": True}, ""),
        # Of another thread, also if nobody answered.
        ((session(), SPOKE), {"t": False, "u": True}, OF_ANOTHER_THREAD),
        ((session(), SPOKE), {"u": True}, OF_ANOTHER_THREAD),
        ((session(),), {"u": True}, OF_ANOTHER_THREAD),
        ((session(None),), {"t": True}, OF_ANOTHER_THREAD),
        ((), {"t": True}, OF_ANOTHER_THREAD),
    ],
)
def test_a_stopped_session_may_lack_its_model_only_if_nobody_answered(
    trial: Trial,
    prints: tuple[JsonObject, ...],
    kept: dict[str, bool],
    why: str,
) -> None:
    log, home = trial.root / "log", trial.root / "a-home"
    log.write_text("".join(f"{json.dumps(line)}\n" for line in prints))
    context: JsonObject = {"type": "turn_context", "payload": {"model": MODEL}}
    for thread, has_model in kept.items():
        name = f"rollout-{thread}.jsonl"
        keep(home / ".codex", name, *([context] if has_model else []), thread=thread)
    seen = codex_arm.read(trial.arm, log, home, was_stopped=True)
    assert seen.problem == why
    assert seen.output_seen is (len(prints) > 1 and prints[1] != talk("error"))


@pytest.mark.parametrize("where", ["printed", "written down"])
def test_a_line_that_was_cut_off_can_have_been_an_answer(trial: Trial, where: str) -> None:
    log, home = trial.root / "log", trial.root / "a-home"
    cut = '{"type": "item.completed", "item": {"text": "All done'
    log.write_text(json.dumps(session()) + "\n" + (cut if where == "printed" else ""))
    path = keep(home / ".codex", "rollout-t.jsonl", thread="t")
    if where != "printed":
        with path.open("a") as file:
            file.write(cut)
    seen = codex_arm.read(trial.arm, log, home, was_stopped=True)
    assert seen.output_seen
    assert seen.problem == "codex does not say which model ran"


def test_the_scorecard_says_what_is_different(trial: Trial) -> None:
    page = render(trial.runner.pack, [trial.run()])
    assert "astra did not run in quite the same way" in page
    for which in (Harness.CLAUDE, Harness.CODEX):
        assert all(difference in page for difference in DIFFERENCES[which])
    alone = trial.runner.pack.model_copy(update={"arms": trial.runner.pack.arms[:1]})
    assert "quite the same way" not in render(alone, [])


# --- Text from outside --------------------------------------------------------------------


def printed(*lines: str | bytes) -> codex_events.Printed:
    raw = b"\n".join(line.encode() if isinstance(line, str) else line for line in lines)
    return codex_events.printed(io.BytesIO(raw))


def test_what_cannot_be_read_is_counted_and_not_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    good = '{"type": "turn.completed", "usage": {"output_tokens": 5}}'
    monkeypatch.setattr(codex_events, "_LONGEST_LINE", 100)
    found = printed("no json", "[1]", b"\xff", "x" * 450, "", good)
    assert (found.unreadable, found.is_complete, found.tokens.output) == (4, True, 5)
    # What follows a long line is a line of its own, also if the long one has just that length.
    for size in (99, 100, 101, 200, 201):
        found = printed("x" * size, good)
        assert (found.unreadable, found.is_complete) == (1, True), size


def test_too_much_is_no_result(trial: Trial) -> None:
    with pytest.raises(TooLargeError):
        codex_events.printed(io.BytesIO(b"{}\n" * 100), most=200)
    trial.monkeypatch.setattr(codex_events.printed, "__defaults__", (200,))
    row = trial.run()
    assert row.outcome is Outcome.INVALID
    assert "codex left too much to read" in row.detail


@pytest.mark.parametrize("wrong", [True, -1, "9", 1.5, None])
def test_a_count_that_is_none_is_not_counted(wrong: object) -> None:
    event = {"type": "turn.completed", "usage": {"output_tokens": wrong}}
    assert printed(json.dumps(event)).tokens.output == 0


CONTEXT: JsonObject = {"type": "turn_context", "payload": {"model": "m"}}


def keep(home: Path, name: str, *lines: JsonObject, thread: str = "") -> Path:
    """With an id of its own, as Codex begins each of its files."""
    about: JsonObject = {"type": "session_meta", "payload": {"id": thread or name}}
    return keep_just(home, name, about, *lines)


def keep_just(home: Path, name: str, *lines: JsonObject) -> Path:
    path = home / "sessions/2026/12/31" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{json.dumps(line)}\n" for line in lines))
    return path


def tokens(output: int) -> JsonObject:
    total: JsonObject = {"output_tokens": output}
    info: JsonObject = {"total_token_usage": total}
    return {"type": "event_msg", "payload": {"type": "token_count", "info": info}}


def test_tokens_are_not_lost_when_codex_counts_from_the_start_again(tmp_path: Path) -> None:
    counts = (tokens(5), tokens(9), tokens(2), tokens(3))
    keep(tmp_path, "rollout-a.jsonl", CONTEXT, *counts)
    keep(tmp_path, "rollout-b.jsonl", CONTEXT, tokens(100))
    found = codex_events.kept(tmp_path)
    # 9 until it began again, 1 after that, and the other session.
    assert (found.tokens.output, found.unreadable) == (9 + 1 + 100, 0)


def by(kind: str, **more: JsonValue) -> JsonObject:
    return {"type": "response_item", "payload": {"type": kind, **more}}


def event(kind: str, **more: JsonValue) -> JsonObject:
    return {"type": "event_msg", "payload": {"type": kind, **more}}


OTHER_ANSWERS: tuple[JsonObject, ...] = (
    {"type": "compacted", "payload": {"message": "what we did"}},
    {"type": "retained_context", "payload": {}},
    by("compaction"),
    event("agent_message", message="done"),
    event("agent_reasoning", text="hm"),
    event("item_completed", item={"type": "AgentMessage"}),
    event("task_complete", last_agent_message="done"),
)


@pytest.mark.parametrize(
    ("lines", "unreadable", "cut"),
    [
        # Before a model is named only the runner and the user speak.
        ((by("message", role="user"), CONTEXT, by("message", role="assistant"), tokens(5)), 0, 0),
        ((by("message", role="assistant"), tokens(5)), 2, 0),
        ((by("reasoning"),), 1, 1),
        ((by("function_call"),), 1, 1),
        ((CONTEXT, by("message", role="assistant")), 0, 1),
        ((CONTEXT, by("message", role="assistant"), tokens(0)), 0, 1),
        # A kind that nobody knows, at each level.
        ((CONTEXT, {"type": "response.item"}), 1, 0),
        ((CONTEXT, {}), 1, 0),
        ((CONTEXT, by("a_new_answer")), 1, 0),
        ((CONTEXT, by("message", role="somebody")), 1, 0),
        ((CONTEXT, event("model_reroute")), 1, 0),
        # What holds an answer without being called one.
        *(((CONTEXT, kind), 0, 1) for kind in OTHER_ANSWERS),
        *(((kind, tokens(5)), 2, 0) for kind in OTHER_ANSWERS),
        ((CONTEXT, event("task_complete", last_agent_message=None)), 0, 0),
        ((event("task_started"), event("user_message"), by("function_call_output")), 0, 0),
    ],
)
def test_each_session_has_to_prove_its_own_answer(
    tmp_path: Path, lines: tuple[JsonObject, ...], unreadable: int, cut: int
) -> None:
    keep(tmp_path, "rollout-a.jsonl", CONTEXT, by("message", role="assistant"), tokens(100))
    keep(tmp_path, "rollout-b.jsonl", *lines)
    found = codex_events.kept(tmp_path)
    assert (found.models, found.unreadable, found.cut) == ({"m"}, unreadable, cut)


def named(thread: JsonValue, key: str = "id") -> JsonObject:
    return {"type": "session_meta", "payload": {key: thread}}


@pytest.mark.parametrize(
    ("lines", "unreadable"),
    [
        ((named("b"), CONTEXT, tokens(5)), 0),
        ((CONTEXT, tokens(5)), 1),
        ((named(""), CONTEXT, tokens(5)), 1),
        ((named(7), CONTEXT, tokens(5)), 1),
        # That one is the id of the first thread, also in the file of a helper.
        ((named("b", "session_id"), CONTEXT, tokens(5)), 1),
        # That of the other file, and two in one file.
        ((named("a"), CONTEXT, tokens(5)), 1),
        ((named("b"), named("c"), CONTEXT, tokens(5)), 1),
        # It was made and nothing was written yet.
        ((), 0),
    ],
)
def test_each_session_has_an_id_of_its_own(
    tmp_path: Path, lines: tuple[JsonObject, ...], unreadable: int
) -> None:
    keep_just(tmp_path, "rollout-a.jsonl", named("a"), CONTEXT, tokens(3))
    keep_just(tmp_path, "rollout-b.jsonl", *lines)
    found = codex_events.kept(tmp_path)
    assert found.unreadable == unreadable
    # What the first one wrote stays its own.
    assert found.threads["a"].written == 3


def test_the_record_of_the_tokens_can_name_another_model(tmp_path: Path) -> None:
    other: JsonObject = {"type": "token_usage_record", "payload": {"model": "n"}}
    keep(tmp_path, "rollout-a.jsonl", CONTEXT, other, tokens(5))
    assert codex_events.kept(tmp_path).models == {"m", "n"}


def test_a_session_that_wrote_nothing_is_no_run(trial: Trial) -> None:
    # Its answer is not in the session file either, so nothing there is incomplete.
    lines = (named("t"), CONTEXT | {"payload": {"model": MODEL}}, tokens(0))
    text = "".join(f"{json.dumps(line)}\n" for line in lines)
    row = trial.run(f"{SOLVE}\n(kept / 'rollout-0.jsonl').write_text({text!r})")
    assert row.outcome is Outcome.INVALID
    assert row.detail == "codex does not say that the model wrote anything"


def test_tokens_of_nobody_are_no_evidence(tmp_path: Path) -> None:
    keep(tmp_path, "rollout-a.jsonl", CONTEXT, tokens(5))
    keep(tmp_path, "rollout-b.jsonl", tokens(5))
    found = codex_events.kept(tmp_path)
    assert (found.models, found.unreadable) == ({"m"}, 1)


def test_a_turn_of_nobody_is_no_evidence(tmp_path: Path) -> None:
    keep(tmp_path, "rollout-a.jsonl", {"type": "turn_context", "payload": {}}, CONTEXT, tokens(5))
    found = codex_events.kept(tmp_path)
    assert (found.models, found.unreadable) == ({"m"}, 1)


def test_only_files_of_its_own_are_read(tmp_path: Path) -> None:
    real = keep(tmp_path / "elsewhere", "rollout-a.jsonl", CONTEXT)
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions/rollout-link.jsonl").symlink_to(real)
    found = codex_events.kept(tmp_path)
    assert (found.models, found.unreadable) == (set(), 1)
    with pytest.raises(TooLargeError):
        codex_events.kept(tmp_path / "elsewhere", most=10)
    assert codex_events.kept(tmp_path / "elsewhere").models == {"m"}


def test_the_version_is_the_number(trial: Trial) -> None:
    assert harness.installed_version(trial.arm.harness) == "0.179.0"
