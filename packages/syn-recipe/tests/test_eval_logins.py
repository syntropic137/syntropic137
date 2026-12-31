"""That every arm runs on a coding plan and gets the project's own instructions. No CLI is started."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from codex_fixtures import install
from recipe_fixtures import AssumeProven
from test_eval_codex import run_main
from test_eval_codex import trial as codex_trial
from test_eval_codex import unproven as codex_unproven
from test_eval_judge import SOLVED
from test_eval_judge import world as claude_world
from test_eval_trial import SOLVE, Unprotected
from test_eval_trial import runner as claude_runner

from syn_recipe.adapters import ADAPTERS
from syn_recipe.capabilities import Harness
from syn_recipe.evals import harness, logins
from syn_recipe.evals.judge import JudgeRefusedError
from syn_recipe.evals.pack import Arm, Outcome, Pack
from syn_recipe.evals.plan_only import PAID_BY_USE
from syn_recipe.evals.prompts import project_instructions
from syn_recipe.evals.sandbox import Host, SandboxError, python
from syn_recipe.evals.scorecard import render
from syn_recipe.evals.trees import git

if TYPE_CHECKING:
    from pathlib import Path

    from test_eval_codex import Trial
    from test_eval_judge import World

    from syn_recipe.evals.runner import Runner
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

# Under the names that their own files give them.
runner, world = claude_runner, claude_world
trial, unproven = codex_trial, codex_unproven

TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"


# --- The kind of login ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("prints", "env", "why"),
    [
        ('{"authMethod": "claude.ai"}', {}, ""),
        ('{"authMethod": "oauth_token"}', {TOKEN: "x"}, ""),
        # It could be from an account that is billed by use.
        ('{"authMethod": "oauth_token"}', {}, "says: oauth_token"),
        ('{"authMethod": "api_key"}', {TOKEN: "x"}, "says: api_key"),
        ('{"authMethod": "api_key_helper"}', {}, "says: api_key_helper"),
        ('{"authMethod": "third_party"}', {}, "says: third_party"),
        ('{"authMethod": "none"}', {}, "says: none"),
        ('{"authMethod": "a-secret"}', {}, "says: nothing that is known here"),
        ('{"loggedIn": true}', {}, "says: nothing that is known here"),
        ("Logged in!", {}, "says: nothing that can be read"),
        ('{"authMethod": "claude.ai"}' + " " * 70_000, {}, "says: nothing that is known here"),
    ],
)
def test_only_the_login_of_a_plan_will_do(
    tmp_path: Path, prints: str, env: dict[str, str], why: str
) -> None:
    program = tmp_path / "claude"
    install(program, f"import sys\nassert sys.argv[1:] == ['auth', 'status']\nprint({prints!r})")
    said = logins.objection_to_claude([str(program), *logins.CLAUDE_STATUS], env, tmp_path)
    assert bool(said) is bool(why)
    assert why in said
    assert "a-secret" not in said


def test_a_program_that_does_not_answer_is_not_logged_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "says: nothing" in logins.objection_to_claude([str(tmp_path / "none")], {}, tmp_path)
    monkeypatch.setattr(logins, "_LIMIT_S", 0.2)
    slow = [python(), "-c", "import time; time.sleep(60)"]
    assert "says: nothing" in logins.objection_to_claude(slow, {}, tmp_path)


def with_login(program: Path, kind: str) -> None:
    program.write_text(
        program.read_text().replace('"authMethod": "claude.ai"', f'"authMethod": "{kind}"')
    )


def test_an_arm_of_claude_code_with_a_metered_login_is_not_started(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", "open(os.environ['CONTROL'] + '/started', 'w')")
    with_login(tmp_path / "bin/claude", "api_key")
    with pytest.raises(SandboxError, match="says: api_key"):
        runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert not (tmp_path / "control/started").exists()


def test_a_judge_with_a_metered_login_is_not_asked(world: World) -> None:
    world.submit(SOLVED)
    (world.root / "control/login").write_text('{"authMethod": "api_key"}')
    with pytest.raises(JudgeRefusedError, match="says: api_key"):
        world.judge()
    assert not world.calls


AGY = """
import json, os, sys
if sys.argv[1] == "--version":
    print("1.6.5")
    sys.exit()
exec(os.environ["AGENT"])
print(json.dumps({"status": "SUCCESS", "usage": {}}))
"""


def test_the_record_says_what_was_checked(
    trial: Trial, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, task = trial.runner, trial.runner.pack.tasks[0]
    assert trial.run().effective.login == "plan"
    monkeypatch.setenv("REPORT", "{}")
    assert runner.run_trial(task, runner.pack.arms[0], 1).effective.login == "plan"
    install(tmp_path / "bin/agy", AGY)
    monkeypatch.setitem(ADAPTERS, Harness.ANTIGRAVITY, AssumeProven(ADAPTERS[Harness.ANTIGRAVITY]))
    about = runner.pack.model_dump(mode="json", by_alias=True)
    about["arms"] = [{"id": "gem", "harness": "antigravity", "model": "gemini-x"}]
    alone = replace(runner, pack=Pack.model_validate(about), out=tmp_path / "out-2")
    row = alone.run_trial(task, alone.pack.arms[0], 1)
    assert (row.outcome, row.effective.login) == (Outcome.RESOLVED, "not checked"), row.detail
    assert "Not checked: whether gem was logged in with a coding plan" in render(alone.pack, [row])


# --- Names of variables -----------------------------------------------------------------------


@pytest.mark.parametrize(
    "option", ["--agent-secret", "--agent-env", "--redact", "--build-env", "--build-secret"]
)
@pytest.mark.parametrize(
    "given", ["A_LOGIN=hunter2", "hunter2 ", "A-hunter2", "2hunter2", "A\nhunter2", "hunter2é"]
)
def test_a_value_in_place_of_a_name_is_neither_kept_nor_shown(
    trial: Trial, option: str, given: str
) -> None:
    said = run_main(trial, option, given)
    assert f"{option} takes the name of a variable alone" in said
    assert "hunter2" not in said
    assert not trial.runner.out.exists() or not list(trial.runner.out.iterdir())


def test_a_plain_name_is_taken() -> None:
    assert Host(Unprotected(), pass_env=("http_proxy", "_A1")).handed == ("http_proxy", "_A1")


@pytest.mark.parametrize(
    ("name", "is_refused"),
    [
        *((f"CLAUDE_CODE_USE_{name}", True) for name in ("BEDROCK", "VERTEX", "FOUNDRY", "MANTLE")),
        ("CLAUDE_CODE_USE_ANTHROPIC_AWS", True),
        ("CLAUDE_CODE_USE_ANTHROPIC_GOOGLE_CLOUD", True),
        ("CLAUDE_CODE_USE_POWERSHELL_TOOL", False),
        (TOKEN, False),
    ],
)
def test_only_a_switch_to_another_provider_is_refused(name: str, is_refused: bool) -> None:
    assert bool(PAID_BY_USE.fullmatch(name)) is is_refused


# --- The project's own instructions ---------------------------------------------------------------


def with_instructions(runner: Runner) -> Runner:
    """The same tasks in a project that has an AGENTS.md, which is there before the fix too."""
    (task,) = runner.pack.tasks
    git("checkout", "-q", task.base, cwd=runner.clone)
    (runner.clone / "AGENTS.md").write_text("Be brief.")
    git("add", "-A", cwd=runner.clone)
    git("commit", "-q", "-m", "x", cwd=runner.clone)
    base = git("rev-parse", "HEAD", cwd=runner.clone)
    git("cherry-pick", task.gold, cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    tasks = (task.model_copy(update={"base": base, "gold": gold}),)
    return replace(runner, pack=runner.pack.model_copy(update={"tasks": tasks}))


NOTES = """
import sys
json.dump([sys.argv, os.path.exists("AGENTS.md")], open(os.environ["CONTROL"] + "/argv", "w"))
"""


@pytest.mark.parametrize("has_file", [True, False])
def test_claude_code_gets_the_instructions_that_the_others_read(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_file: bool
) -> None:
    mine = with_instructions(runner) if has_file else runner
    monkeypatch.setenv("AGENT", f"{NOTES}\n{SOLVE}")
    row = mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail
    argv, is_there = json.loads((tmp_path / "control/argv").read_text())
    flag = "--append-system-prompt-file"
    assert (flag in argv, is_there) == (has_file, has_file)
    if has_file:
        path = argv[argv.index(flag) + 1]
        assert path == str((mine.out / "trials" / row.attempt / "workspace/AGENTS.md").resolve())


@pytest.mark.parametrize("which", ["codex", "antigravity"])
def test_who_reads_the_file_alone_is_not_given_it_again(tmp_path: Path, which: str) -> None:
    about: JsonObject = {"id": "x", "harness": which, "model": "m"}
    arm = Arm.model_validate(about | ({"effort": "high"} if which == "codex" else {}))
    without, given = (
        harness._argv(arm, "do it", None, (), path) for path in (None, tmp_path / "AGENTS.md")
    )
    assert without == given


def test_a_link_to_the_host_is_no_instruction(tmp_path: Path) -> None:
    workspace, path = tmp_path / "work", tmp_path / "work/AGENTS.md"
    workspace.mkdir()
    assert project_instructions(workspace) is None
    (tmp_path / "private").write_text("x")
    path.symlink_to(tmp_path / "private")
    assert project_instructions(workspace) is None
    path.unlink()
    (workspace / "CLAUDE.md").write_text("x")
    path.symlink_to("CLAUDE.md")
    assert project_instructions(workspace) == path
    path.unlink()
    path.touch()
    assert project_instructions(workspace) is None
