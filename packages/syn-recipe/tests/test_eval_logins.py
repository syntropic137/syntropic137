"""That every arm runs on a coding plan and gets the project's own instructions. No CLI is started."""

from __future__ import annotations

import contextlib
import json
import os
import stat
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from codex_fixtures import install
from test_eval_codex import run_main
from test_eval_codex import trial as codex_trial
from test_eval_codex import unproven as codex_unproven
from test_eval_judge import SOLVED
from test_eval_judge import world as claude_world
from test_eval_trial import SOLVE, Unprotected
from test_eval_trial import runner as claude_runner

from syn_recipe.capabilities import Harness
from syn_recipe.evals import __main__ as evals_main
from syn_recipe.evals import harness, homes, judge, logins, trees
from syn_recipe.evals.grading import UnusableTaskError
from syn_recipe.evals.homes import HomeLeftError
from syn_recipe.evals.judge import JudgeRefusedError
from syn_recipe.evals.kept import ExperimentChangedError
from syn_recipe.evals.logins import Login, NoPlanError
from syn_recipe.evals.pack import Arm, Outcome
from syn_recipe.evals.plan_only import PAID_BY_USE
from syn_recipe.evals.prompts import project_instructions, refuse_long_instructions
from syn_recipe.evals.runner import Runner, read_rows
from syn_recipe.evals.sandbox import Host, SandboxError, python
from syn_recipe.evals.trees import git

if TYPE_CHECKING:
    from test_eval_codex import Trial
    from test_eval_judge import World

    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

# Under the names that their own files give them.
runner, world = claude_runner, claude_world
trial, unproven = codex_trial, codex_unproven

TOKEN = "CLAUDE_CODE_OAUTH_TOKEN"


# --- The kind of login ----------------------------------------------------------------------


GOOD = '{"loggedIn": true, "authMethod": "oauth_token"}'


def asked(which: Harness, tmp_path: Path, body: str, env: dict[str, str] | None = None) -> Login:
    program = tmp_path / which
    install(program, f"import sys\n{body}")
    argv = logins.command(which, str(program))
    assert argv
    return Login(which, argv, env or {}, tmp_path)


@pytest.mark.parametrize(
    ("prints", "code", "env", "why"),
    [
        (GOOD, 0, {TOKEN: "x"}, ""),
        # It could be from an account that is billed by use.
        (GOOD, 0, {}, "says: oauth_token"),
        # From a file or a keychain, which the empty home does not have.
        ('{"loggedIn": true, "authMethod": "claude.ai"}', 0, {TOKEN: "x"}, "says: claude.ai"),
        ('{"loggedIn": true, "authMethod": "api_key"}', 0, {TOKEN: "x"}, "says: api_key"),
        ('{"loggedIn": true, "authMethod": "api_key_helper"}', 0, {}, "says: api_key_helper"),
        ('{"loggedIn": true, "authMethod": "third_party"}', 0, {}, "says: third_party"),
        ('{"loggedIn": true, "authMethod": "none"}', 0, {}, "says: none"),
        ('{"loggedIn": true, "authMethod": "a-secret"}', 0, {}, "says: nothing that is known here"),
        # An answer counts only whole: a kind, "logged in", and an end without an error.
        ('{"loggedIn": true}', 0, {}, "says: nothing that is known here"),
        ('{"authMethod": "oauth_token"}', 0, {TOKEN: "x"}, "says: not logged in"),
        (GOOD.replace("true", "false"), 0, {TOKEN: "x"}, "says: not logged in"),
        (GOOD.replace("true", '"true"'), 0, {TOKEN: "x"}, "says: not logged in"),
        (GOOD, 1, {TOKEN: "x"}, "says: oauth_token, and ends with 1"),
        (GOOD[:-1], 0, {TOKEN: "x"}, "says: nothing that can be read"),
        ("Logged in!", 0, {}, "says: nothing that can be read"),
        (GOOD + " " * 70_000, 0, {TOKEN: "x"}, "says: nothing that is known here"),
    ],
)
def test_only_the_login_of_a_plan_will_do(
    tmp_path: Path, prints: str, code: int, env: dict[str, str], why: str
) -> None:
    body = f"assert sys.argv[1:] == ['auth', 'status']\nprint({prints!r})\nsys.exit({code})"
    login = asked(Harness.CLAUDE, tmp_path, body, env)
    if not why:
        assert login.kind()
        return
    with pytest.raises(NoPlanError, match=why) as said:
        login.kind()
    assert "a-secret" not in str(said.value)


@pytest.mark.parametrize(
    ("prints", "code", "is_plan"),
    [
        ("Logged in using ChatGPT\n", 0, True),
        ("WARNING: slow today\nLogged in using access token\n", 0, True),
        ("Logged in using personal access token\n", 0, True),
        ("Logged in using ChatGPT\n", 1, False),
        # Without its end it could go on.
        ("Logged in using ChatGPT", 0, False),
        ("Logged in using ChatGPT\nLogged in using Amazon Bedrock API key\n", 0, False),
        ("Logged in using workload identity\n", 0, False),
        ("API key configured - sk-abc***def\n", 0, False),
        ("Not logged in\n", 1, False),
        ("", 0, False),
    ],
)
def test_codex_has_to_name_the_login_of_a_plan(
    tmp_path: Path, prints: str, code: int, is_plan: bool
) -> None:
    body = f"assert sys.argv[1:3] == ['login', 'status']\nsys.stderr.write({prints!r})\nsys.exit({code})"
    login = asked(Harness.CODEX, tmp_path, body)
    if is_plan:
        assert login.kind() in prints
        return
    with pytest.raises(NoPlanError, match="codex has to be logged in with a coding plan") as said:
        login.kind()
    assert "sk-abc" not in str(said.value)


def test_a_program_that_does_not_answer_is_not_logged_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(NoPlanError, match="says: nothing"):
        Login(Harness.CLAUDE, [str(tmp_path / "none")], {}, tmp_path).kind()
    monkeypatch.setattr(logins, "_LIMIT_S", 0.2)
    slow = [python(), "-c", "import time; time.sleep(60)"]
    with pytest.raises(NoPlanError, match="says: nothing"):
        Login(Harness.CLAUDE, slow, {}, tmp_path).kind()


@pytest.mark.parametrize(
    ("slow", "says", "is_plan", "times"),
    [
        (0, GOOD, True, 1),
        (1, GOOD, True, 2),
        (2, GOOD, False, 2),
        # An answer is an answer.
        (0, GOOD.replace("true", "false"), False, 1),
        (1, GOOD.replace("true", "false"), False, 2),
        (0, "", False, 1),
    ],
)
def test_only_a_status_that_does_not_come_in_time_is_asked_for_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slow: int,
    says: str,
    is_plan: bool,
    times: int,
) -> None:
    asked: list[float] = []
    run = subprocess.run

    def late(argv: list[str], **how: object) -> object:
        asked.append(1)
        if len(asked) <= slow:
            raise subprocess.TimeoutExpired(argv, 60)
        return run(argv, **how)

    monkeypatch.setattr(logins.subprocess, "run", late)
    answers = [python(), "-c", f"print({says!r})"]
    login = Login(Harness.CLAUDE, answers, {TOKEN: "x"}, tmp_path)
    assert bool(login.objection("oauth_token")) is not is_plan
    assert len(asked) == times


def with_login(program: Path, said: str) -> None:
    """``said`` is Python, for what stands in place of the kind."""
    text = program.read_text()
    assert text.count('"authMethod": kind') == 1
    program.write_text(text.replace('"authMethod": kind', f'"authMethod": {said}'))


def test_an_arm_of_claude_code_with_a_metered_login_is_not_started(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", "open(os.environ['CONTROL'] + '/started', 'w')")
    with_login(tmp_path / "bin/claude", '"api_key"')
    with pytest.raises(SandboxError, match="says: api_key"):
        runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert not (tmp_path / "control/started").exists()


def test_a_codex_arm_with_another_login_is_not_started(trial: Trial) -> None:
    (trial.root / "bin/codex-login").write_text("API key configured - sk-abc***def")
    with pytest.raises(SandboxError, match="something else than the login of a plan"):
        trial.run()
    assert not trial.was_started


def test_a_login_that_changes_makes_the_run_invalid(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = "os.path.exists(os.environ['CONTROL'] + '/started')"
    with_login(tmp_path / "bin/claude", f"'api_key' if {marker} else 'oauth_token'")
    monkeypatch.setenv("AGENT", f"open(os.environ['CONTROL'] + '/started', 'w')\n{SOLVE}")
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.effective.login) == (Outcome.INVALID, "lost")
    assert row.detail.startswith("lost its login: the login is not the same after the session")
    assert "says: api_key" in row.detail
    # An agent that failed could have done it, so it gets no other try.
    assert runner.is_done(task, arm, 1)
    with pytest.raises(ExperimentChangedError, match="already has a result"):
        runner.run_trial(task, arm, 1)
    assert not runner.is_done(task, arm, 2)


def run_here(trial: Trial, *more: str) -> str:
    """The command, with the runner of the tests, which needs no Linux."""
    with trial.monkeypatch.context() as patch:
        patch.setattr(evals_main, "_runner", lambda *_: trial.runner)
        return run_main(trial, "--arm", "astra", *more)


def test_a_run_that_lost_its_login_is_not_repeated_by_the_command(trial: Trial) -> None:
    (trial.root / "bin/codex-login").write_text("Logged in using ChatGPT\nNot logged in")
    trial.run("raise SystemExit(3)")
    (row,) = read_rows(trial.runner.out)
    # What else went wrong is said too, and does not make it a run that is repeated.
    assert row.detail.startswith("lost its login: ")
    assert row.detail.endswith("; codex ended with turn.started")
    (trial.root / "bin/codex-login").write_text("Logged in using ChatGPT")
    assert run_here(trial, "--trials", "1") == "0"
    assert read_rows(trial.runner.out) == [row]


def test_a_login_that_was_bad_before_the_session_takes_no_trial(trial: Trial) -> None:
    (trial.root / "bin/codex-login").write_text("Not logged in")
    with pytest.raises(SandboxError, match="has to be logged in"):
        trial.run()
    assert not read_rows(trial.runner.out)
    (trial.root / "bin/codex-login").write_text("Logged in using ChatGPT")
    assert trial.run().outcome is Outcome.RESOLVED


def test_one_plan_for_another_is_a_change_too(trial: Trial) -> None:
    kinds = ("Logged in using ChatGPT", "Logged in using access token")
    (trial.root / "bin/codex-login").write_text("\n".join(kinds))
    row = trial.run()
    assert row.outcome is Outcome.INVALID
    assert "the login changed in the session" in row.detail


def test_the_login_is_asked_where_and_as_the_session_runs(trial: Trial) -> None:
    # Also if the agent closes its directories before the second time.
    here = trial.root / "here"
    notes = "json.dumps([os.getcwd(), dict(os.environ)]) + '\\n'"
    closes = "os.chmod(os.environ['HOME'], 0)\nos.chmod('.', 0)"
    rows = [
        trial.run(f"open({str(here)!r}, 'a').write({notes})\n{SOLVE}\n{closes}"),
        trial.runner.run_trial(trial.runner.pack.tasks[0], trial.runner.pack.arms[0], 1),
    ]
    assert [row.outcome for row in rows] == [Outcome.RESOLVED] * 2, rows
    sessions = here.read_text().splitlines()
    asked = (trial.root / "bin/asked-in", trial.root / "control/asked-in")
    assert [path.read_text().splitlines() for path in asked] == [[line] * 2 for line in sessions]


def test_a_judge_is_asked_for_its_login_where_it_answers(world: World) -> None:
    world.submit(SOLVED)
    assert world.judge()
    (call,) = world.calls
    lines = (world.root / "control/asked-in").read_text().splitlines()
    # The first is from the start, before there is anything to judge.
    assert [json.loads(line) for line in lines[1:]] == [[call["cwd"], call["env"]]] * 2


def test_a_judge_of_claude_code_needs_the_token(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.submit(SOLVED)
    monkeypatch.delenv(TOKEN)
    with pytest.raises(JudgeRefusedError, match="says: oauth_token"):
        world.judge()
    assert not world.calls


def test_a_session_that_the_clock_stopped_is_no_loss_on_another_login(trial: Trial) -> None:
    (trial.root / "bin/codex-login").write_text("Logged in using ChatGPT\nNot logged in")
    protocol = trial.runner.pack.protocol.model_copy(update={"wall_limit_s": 8})
    pack = trial.runner.pack.model_copy(update={"protocol": protocol})
    row = replace(trial, runner=replace(trial.runner, pack=pack)).run("time.sleep(600)")
    assert (row.outcome, row.effective.login) == (Outcome.INVALID, "lost")


def test_a_judge_with_a_metered_login_is_not_asked(world: World) -> None:
    world.submit(SOLVED)
    (world.root / "control/login").write_text('{"loggedIn": true, "authMethod": "api_key"}')
    with pytest.raises(JudgeRefusedError, match="says: api_key"):
        world.judge()
    assert not world.calls


def test_a_judge_is_asked_for_its_login_around_every_session(world: World) -> None:
    world.submit(SOLVED)
    metered = GOOD.replace("oauth_token", "api_key")
    # At the start, before the first request, and after it.
    (world.root / "control/login").write_text("\n".join((GOOD, GOOD, metered)))
    with pytest.raises(JudgeRefusedError, match="says: api_key"):
        world.judge()
    # Its answer was good, and is not kept. The second request was never made.
    assert len(world.calls) == 1
    assert not world.kept
    (world.root / "control/login").write_text("\n".join((GOOD, metered)))
    with pytest.raises(JudgeRefusedError, match="says: api_key"):
        world.judge()
    assert len(world.calls) == 1


# --- One version of what is kept ----------------------------------------------------------


def test_a_row_of_another_version_is_refused(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    path = runner.out / "trials" / row.attempt / "row.json"
    path.write_text(path.read_text().replace("apss.scorecard-run/v2", "apss.scorecard-run/v1"))
    with pytest.raises(ExperimentChangedError, match="is not what this version writes"):
        read_rows(runner.out)


# --- Nothing stays in a home --------------------------------------------------------------

SECRET = "hunter2-the-login"


@pytest.mark.parametrize("ends", ["well", "badly"])
def test_a_trial_leaves_no_login_behind(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    ours = tmp_path / "ours"
    ours.mkdir(mode=0o711)
    (ours / "auth.json").write_text(SECRET)
    # Of a trial that was interrupted.
    old = runner.out / "trials/0123456789abcdef/home/.codex"
    copies = f"""
home = os.environ["HOME"]
os.makedirs(home + "/deep/er")
open(home + "/deep/er/copy", "w").write({SECRET!r})
os.symlink({str(ours)!r}, home + "/outside")
os.chmod(home + "/deep/er", 0)
os.chmod(home + "/deep", 0)
os.makedirs({str(old)!r})
open({str(old / "auth.json")!r}, "w").write({SECRET!r})
os.chmod({str(old.parent)!r}, 0)
{SOLVE}
os.chmod(home, 0)
"""
    monkeypatch.setenv("AGENT", copies)
    # The directory of the process does not matter.
    monkeypatch.chdir(tmp_path)
    mine = replace(runner, out=Path(runner.out.name))
    if ends == "badly":
        monkeypatch.setattr(harness, "_session", lambda *_: os.chdir("/") or 1 / 0)
        with pytest.raises(ZeroDivisionError):
            mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    else:
        row = mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
        assert row.outcome is Outcome.RESOLVED, row.detail
    assert not list(runner.out.glob("trials/*/home"))
    # Only what was in there is gone, and nothing behind a link of the agent was touched.
    assert (ours / "auth.json").read_text() == SECRET
    assert stat.S_IMODE(ours.stat().st_mode) == 0o711


def test_a_home_is_gone_before_anything_is_done_with_the_work(trial: Trial) -> None:
    there: list[list[Path]] = []
    submit = Runner._submit

    def watched(self: Runner, *more: object) -> object:
        there.append(list(self.out.glob("trials/*/home")))
        return submit(self, *more)

    trial.monkeypatch.setattr(Runner, "_submit", watched)
    row = trial.with_login().run()
    assert (row.outcome, there) == (Outcome.RESOLVED, [[]])
    # What was in it has been read all the same.
    assert row.effective.observed_models == (trial.arm.model,)


def test_a_home_that_cannot_be_removed_stops_before_the_grading(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    count = "open(os.environ['CONTROL'] + '/sessions', 'a').write('x')"
    monkeypatch.setenv("AGENT", f"{SOLVE}; {count}")
    monkeypatch.setattr(homes, "try_to_remove", lambda _: None)
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    with pytest.raises(HomeLeftError, match="which can hold a login") as left:
        runner.run_trial(task, arm, 1)
    # The session is paid for, and its work is kept.
    (waiting,) = read_rows(runner.out)
    home = runner.out / "trials" / waiting.attempt / "home"
    assert str(left.value) == f"delete {home}, which can hold a login"
    assert waiting.outcome is Outcome.INFRA
    # The first error stays the first.
    with monkeypatch.context() as patch:
        patch.setattr(harness, "_session", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError, match="division") as stopped:
            runner.run_trial(task, arm, 2)
    assert f"delete {home}, which can hold a login" in stopped.value.__notes__[0]
    # Once it can be removed, it is, and the same work is graded.
    monkeypatch.setattr(homes, "try_to_remove", trees.try_to_remove)
    homes.clear(runner.out)
    assert not list(runner.out.glob("trials/*/home"))
    for trial in runner.out.glob("trials/*"):
        (trial / "given-up").touch()
    assert runner.run_trial(task, arm, 1).outcome is Outcome.RESOLVED
    assert (tmp_path / "control/sessions").read_text() == "xx"


def left_over(out: Path, name: str = "0123456789abcdef") -> Path:
    """Of a runner that was killed in the middle of a session."""
    home = out / "trials" / name / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex/auth.json").write_text(SECRET)
    return home


def test_a_start_removes_homes_before_it_looks_for_work(trial: Trial) -> None:
    trial.run()
    ours, theirs = left_over(trial.runner.out), left_over(trial.runner.out, "somebody-else")
    # There is nothing left to do, and it does not matter where it is started.
    assert run_here(trial, "--trials", "1") == "0"
    assert not ours.exists()
    assert theirs.exists()
    left_over(trial.runner.out, "fedcba9876543210")
    with trial.monkeypatch.context() as patch:
        patch.setattr(homes, "try_to_remove", lambda _: None)
        said = run_here(trial, "--trials", "2")
    assert said.startswith("stopped: delete ")
    assert "/trials/fedcba9876543210/home, which can hold a login" in said
    assert len(read_rows(trial.runner.out)) == 1


@pytest.mark.parametrize(
    "linked", ["trials", "trials/0123456789abcdef", "trials/0123456789abcdef/home"]
)
def test_no_home_is_removed_through_a_link(tmp_path: Path, linked: str) -> None:
    elsewhere, out = tmp_path / "elsewhere", tmp_path / "out"
    home = left_over(elsewhere)
    (out / linked).parent.mkdir(parents=True)
    (out / linked).symlink_to(elsewhere / linked)
    with pytest.raises(HomeLeftError, match=f"{out.resolve() / linked} is a link"):
        homes.clear(out)
    assert (home / ".codex/auth.json").read_text() == SECRET
    assert (out / linked).is_symlink()


def test_a_judge_removes_homes_of_trials_first(world: World) -> None:
    world.submit(SOLVED)
    home = left_over(world.out)
    line = ("judge", str(world.root / "pack.yaml"), "--clone", str(world.clone))
    args = evals_main._parser().parse_args([*line, "--out", str(world.out)])
    with pytest.raises(JudgeRefusedError, match="name at least one judge"):
        evals_main._judge(args, world.pack, list(world.pack.tasks), list(world.pack.arms))
    assert not home.exists()


def test_the_command_shows_what_could_not_be_removed(trial: Trial) -> None:
    def stopped(_: object) -> int:
        err = SandboxError("no login")
        err.add_note("delete /a/home")
        raise err

    trial.monkeypatch.setattr(evals_main, "_run", stopped)
    assert run_main(trial) == "stopped: no login\ndelete /a/home"


@pytest.fixture
def only_the_first_is_removed(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The home for the question about the login, before there is a request."""
    world.submit(SOLVED)
    monkeypatch.setattr(tempfile, "tempdir", str(world.root))
    turns = iter((trees.try_to_remove,))
    monkeypatch.setattr(homes, "try_to_remove", lambda p: next(turns, lambda _: None)(p))


@pytest.mark.usefixtures("only_the_first_is_removed")
@pytest.mark.parametrize("brain", ["", "code = 1"], ids=["with an answer", "without one"])
def test_a_judge_whose_home_stays_is_not_asked_again(world: World, brain: str) -> None:
    world.think(brain)
    with pytest.raises(JudgeRefusedError, match="which can hold a login") as stopped:
        world.judge()
    said = str(stopped.value)
    # What went wrong in the first place comes first.
    assert said.startswith("claude exited with 1; delete " if brain else "delete ")
    (call,) = world.calls
    assert str(Path(call["env"]["HOME"]).parent) in said
    assert not world.kept


@pytest.mark.usefixtures("only_the_first_is_removed")
def test_what_was_noted_beside_an_error_is_not_lost(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(_: object) -> None:
        raise OSError("too busy")

    monkeypatch.setattr(judge, "_printed", fails)
    with pytest.raises(JudgeRefusedError, match="could not be started: too busy") as stopped:
        world.judge()
    (note,) = stopped.value.__notes__
    assert "which can hold a login" in note


def test_a_judge_does_not_start_if_its_first_home_stays(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.submit(SOLVED)
    monkeypatch.setattr(tempfile, "tempdir", str(world.root))
    monkeypatch.setattr(homes, "try_to_remove", lambda _: None)
    with pytest.raises(JudgeRefusedError, match="which can hold a login"):
        world.judge()
    assert not world.calls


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


@pytest.mark.parametrize("whose", ["agent", "build"])
@pytest.mark.parametrize("name", [TOKEN, "CODEX_ACCESS_TOKEN", "gemini_token"])
def test_a_login_is_never_handed_over_as_a_setting(trial: Trial, name: str, whose: str) -> None:
    # A digest of a setting is kept, and a changed one stops the experiment.
    said = run_main(trial, f"--{whose}-env", name)
    assert f"{name} is a login; hand it over with --{whose}-secret" in said
    assert not trial.runner.out.exists() or not list(trial.runner.out.iterdir())
    assert Host(Unprotected(), pass_secrets=(name,)).handed == (name,)
    assert Host(Unprotected(), build_secrets=(name,)).hidden_names == (name,)
    # A limit is none.
    limit = ("CLAUDE_CODE_MAX_OUTPUT_TOKENS",)
    assert Host(Unprotected(), pass_env=limit, build_env=limit)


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


def with_instructions(runner: Runner, size: int = 9, name: str = "AGENTS.md") -> Runner:
    """The same tasks in a project that has an AGENTS.md, which is there before the fix too."""
    (task,) = runner.pack.tasks
    git("checkout", "-q", task.base, cwd=runner.clone)
    (runner.clone / name).write_text("Be brief.".ljust(size))
    if name != "AGENTS.md":
        (runner.clone / "AGENTS.md").symlink_to(name)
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


@pytest.mark.parametrize("name", ["AGENTS.md", "CLAUDE.md"])
def test_a_project_with_long_instructions_is_refused(
    runner: Runner, tmp_path: Path, name: str
) -> None:
    mine = with_arms(with_instructions(runner, 24_001, name), "claude", "codex", "antigravity")
    with pytest.raises(UnusableTaskError, match=r"AGENTS\.md has 24001 bytes, and more than 24000"):
        mine.prepare(mine.pack.tasks[0])
    # Nothing was built for it either.
    assert not list((tmp_path / "control").iterdir())


def with_arms(runner: Runner, *which: str) -> Runner:
    effort = {"effort": "high"}
    arms = tuple(
        Arm.model_validate(
            {"id": name, "harness": name, "model": "m"} | ({} if name == "antigravity" else effort)
        )
        for name in which
    )
    return replace(runner, pack=runner.pack.model_copy(update={"arms": arms}))


@pytest.mark.parametrize(
    ("which", "size", "is_fine"),
    [
        (("claude", "antigravity"), 24_000, True),
        (("claude", "codex"), 32_768, True),
        (("claude", "codex"), 32_769, False),
        (("claude",), 100_000, True),
    ],
)
def test_only_the_arms_of_the_pack_limit_the_instructions(
    runner: Runner, which: tuple[str, ...], size: int, is_fine: bool
) -> None:
    mine = with_arms(with_instructions(runner, size), *which)
    refused = pytest.raises(UnusableTaskError, match=f"has {size} bytes")
    with contextlib.nullcontext() if is_fine else refused:
        refuse_long_instructions(mine.clone, mine.pack, mine.pack.tasks[0])


def test_who_reads_the_file_alone_is_not_given_it_again(tmp_path: Path) -> None:
    about: JsonObject = {"id": "x", "harness": "codex", "model": "m", "effort": "high"}
    arm = Arm.model_validate(about)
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
