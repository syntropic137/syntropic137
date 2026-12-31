"""Whole trials with a Codex arm: the real runner, hooks and broker, and a fake ``codex``."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from codex_fixtures import ARM, install
from recipe_fixtures import AssumeProven
from test_eval_trial import BUILD, SOLVE
from test_eval_trial import runner as claude_runner

from syn_recipe.adapters import ADAPTERS
from syn_recipe.bundle import LaunchRefusedError
from syn_recipe.capabilities import Harness
from syn_recipe.evals import codex_events, codex_flags, harness
from syn_recipe.evals.__main__ import main
from syn_recipe.evals.codex_arm import DIFFERENCES
from syn_recipe.evals.codex_events import TooLargeError
from syn_recipe.evals.pack import Arm, Outcome, Pack, Row
from syn_recipe.evals.plan_only import PAID_BY_USE
from syn_recipe.evals.runner import read_rows
from syn_recipe.evals.sandbox import SandboxError
from syn_recipe.evals.scorecard import render

if TYPE_CHECKING:
    from syn_recipe.evals.runner import Runner
    from syn_recipe.runtime.hook_dispatch import JsonObject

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

    def with_home(self, *names: str) -> Trial:
        home = self.root / "agent-home"
        (home / ".codex").mkdir(parents=True)
        for name in names:
            (home / ".codex" / name).write_text("{}")
        assert self.runner.host
        return replace(self, runner=replace(self.runner, host=replace(self.runner.host, home=home)))

    @property
    def seen(self) -> JsonObject:
        return json.loads((self.root / "control/seen.json").read_text())

    @property
    def was_started(self) -> bool:
        return (self.root / "control/seen.json").exists()


@pytest.fixture
def unproven(runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Trial:
    install(tmp_path / "bin/codex", ARM)
    for name in list(os.environ):
        if PAID_BY_USE.fullmatch(name):
            monkeypatch.delenv(name)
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
        "project_doc_max_bytes": 0,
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
    (home,) = (trial.runner.out / "trials").glob("*/home")
    env = trial.seen["env"]
    assert isinstance(env, dict)
    assert env["CODEX_HOME"] == str(home.resolve() / ".codex")
    assert trial.seen["hooks"] == (home.parent / "bundle/codex-home/hooks.json").read_text()
    # Of the check and of the session.
    assert sum(home.resolve() / ".codex/hooks.json" in paths for paths in shown) >= 2


def test_an_agent_that_changes_its_hooks_has_broken_a_rule(trial: Trial) -> None:
    row = trial.run(f"{SOLVE}\n(own / 'hooks.json').write_text('{{}}')")
    assert any("hooks.json changed since it was compiled" in rule for rule in row.rules_broken)
    assert row.outcome is not Outcome.RESOLVED


# --- What Codex cannot be trusted with is refused, before anything is paid ------------------


def run_main(trial: Trial) -> str:
    about = trial.runner.pack.model_dump(mode="json", by_alias=True)
    (trial.root / "pack.yaml").write_text(json.dumps(about))
    places = ("--recipe", str(trial.runner.recipe.root), "--clone", str(trial.runner.clone))
    line = ["evals", "run", str(trial.root / "pack.yaml"), *places, "--out", str(trial.runner.out)]
    trial.monkeypatch.setattr(sys, "argv", line)
    with pytest.raises(SystemExit) as ended:
        main()
    return str(ended.value.code)


def test_no_session_starts_while_the_hooks_of_codex_are_unproven(unproven: Trial) -> None:
    # Not even one of the other arm, which comes first.
    assert "not proven here" in run_main(unproven)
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


def test_codex_without_its_own_sandbox_is_not_a_bad_model(trial: Trial) -> None:
    (trial.root / "control/no-sandbox").touch()
    with pytest.raises(SandboxError, match=r"does not reach the build broker here .*namespace"):
        trial.run()
    assert not trial.was_started
    # Nothing was paid, so nothing is in the way of the next try.
    (trial.root / "control/no-sandbox").unlink()
    assert trial.run().outcome is Outcome.RESOLVED


@pytest.mark.parametrize("extra", ["AGENTS.md", "config.toml", "hooks.json"])
def test_only_a_login_comes_with_the_home(trial: Trial, extra: str) -> None:
    with pytest.raises(SandboxError, match=r"may hold auth\.json and nothing else"):
        trial.with_home("auth.json", extra).run()
    assert not trial.was_started


def test_a_login_in_the_home_is_there(trial: Trial) -> None:
    row = trial.with_home("auth.json").run()
    assert row.outcome is Outcome.RESOLVED, row.detail
    assert trial.seen["home"] == ["auth.json", "hooks.json"]


# --- What a session was -----------------------------------------------------------------


def rerouted(model: str) -> JsonObject:
    said = f"model rerouted: {MODEL} -> {model} (HighRiskCyberActivity)"
    return {"type": "item.completed", "item": {"id": "i", "type": "error", "message": said}}


@pytest.mark.parametrize(
    ("report", "why"),
    [
        ({"models": ["gpt-5"]}, f"asked for {MODEL}, ran gpt-5"),
        ({"models": [MODEL, "gpt-5"]}, f"asked for {MODEL}, ran gpt-5, {MODEL}"),
        ({"lines": [rerouted("gpt-5.2")]}, f"asked for {MODEL}, ran gpt-5.2, {MODEL}"),
        ({"models": []}, "codex does not say which model ran"),
        ({"ends": False}, "codex ended with turn.started"),
        (
            {"ends": False, "lines": [{"type": "turn.failed", "error": {"message": "x"}}]},
            "codex ended with turn.failed",
        ),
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


def test_the_scorecard_says_what_is_different(trial: Trial) -> None:
    page = render(trial.runner.pack, [trial.run()])
    assert "astra did not run in quite the same way" in page
    assert all(difference in page for difference in DIFFERENCES)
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


def keep(home: Path, name: str, *lines: JsonObject) -> Path:
    path = home / "sessions/2026/12/31" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{json.dumps(line)}\n" for line in lines))
    return path


def tokens(output: int) -> JsonObject:
    total: JsonObject = {"output_tokens": output}
    info: JsonObject = {"total_token_usage": total}
    return {"type": "event_msg", "payload": {"type": "token_count", "info": info}}


def test_tokens_are_not_lost_when_codex_counts_from_the_start_again(tmp_path: Path) -> None:
    keep(tmp_path, "rollout-a.jsonl", tokens(5), tokens(9), tokens(2), tokens(3))
    keep(tmp_path, "rollout-b.jsonl", tokens(100))
    # 9 until it began again, 1 after that, and the other session.
    assert codex_events.kept(tmp_path).tokens.output == 9 + 1 + 100


def test_only_files_of_its_own_are_read(tmp_path: Path) -> None:
    context: JsonObject = {"type": "turn_context", "payload": {"model": "m"}}
    real = keep(tmp_path / "elsewhere", "rollout-a.jsonl", context)
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions/rollout-link.jsonl").symlink_to(real)
    assert not codex_events.kept(tmp_path).models
    with pytest.raises(TooLargeError):
        codex_events.kept(tmp_path / "elsewhere", most=10)
    assert codex_events.kept(tmp_path / "elsewhere").models == {"m"}


def test_the_version_is_the_number(trial: Trial) -> None:
    assert harness.installed_version(trial.arm.harness) == "0.179.0"


# --- The probe that has to prove the hooks --------------------------------------------------

PROBE = Path(__file__).parents[1] / "conformance/probe.py"


def probe(trial: Trial, **env: str) -> subprocess.CompletedProcess[str]:
    """``deny`` and the two controls, with a program that runs no hook at all."""
    kept = trial.root / "probed"
    line = [sys.executable, str(PROBE), "codex", "--model", MODEL, "--only", "deny"]
    return subprocess.run(
        [*line, "--jobs", "1", "--keep", str(kept)],
        env={**os.environ, "AGENT": "Path('marker.txt').touch()", **env},
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_probe_starts_no_codex_without_a_plan_login(unproven: Trial) -> None:
    unproven.monkeypatch.delenv("CODEX_ACCESS_TOKEN", raising=False)
    assert "CODEX_ACCESS_TOKEN" in probe(unproven).stderr
    said = probe(unproven, CODEX_ACCESS_TOKEN="t", OPENAI_API_KEY="k").stderr
    assert "unset OPENAI_API_KEY" in said
    assert not unproven.was_started


def test_the_probe_starts_codex_as_an_arm_does(unproven: Trial) -> None:
    done = probe(unproven, CODEX_ACCESS_TOKEN="t")
    assert done.returncode == 1, done.stderr
    assert "codex 0.179.0" in done.stdout
    assert "A CONTROL FAILED" in done.stdout
    cases = json.loads((unproven.root / "probed/report.json").read_text())["cases"]
    # The agent's own words, and not the events around them.
    assert {case["case"]: case["reply"] for case in cases} == {
        "allow": "done",
        "unguarded": "done",
        "deny": "done",
    }
    settings = unproven.seen["settings"]
    assert isinstance(settings, dict)
    assert settings["sandbox_mode"] == "workspace-write"
