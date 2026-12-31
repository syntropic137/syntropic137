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

from syn_recipe import bundle
from syn_recipe.adapters import ADAPTERS
from syn_recipe.capabilities import Harness
from syn_recipe.evals import evidence, harness, logins
from syn_recipe.evals.grading import UnusableTaskError
from syn_recipe.evals.judge import JudgeRefusedError
from syn_recipe.evals.logins import Login, NoPlanError
from syn_recipe.evals.pack import Arm, Outcome, Pack, Row
from syn_recipe.evals.plan_only import PAID_BY_USE
from syn_recipe.evals.prompts import MOST_INSTRUCTIONS, project_instructions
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


GOOD = '{"loggedIn": true, "authMethod": "claude.ai"}'


def asked(which: Harness, tmp_path: Path, body: str, env: dict[str, str] | None = None) -> Login:
    program = tmp_path / which
    install(program, f"import sys\n{body}")
    argv = logins.command(which, str(program))
    assert argv
    return Login(which, argv, env or {}, tmp_path)


@pytest.mark.parametrize(
    ("prints", "code", "env", "why"),
    [
        (GOOD, 0, {}, ""),
        ('{"loggedIn": true, "authMethod": "oauth_token"}', 0, {TOKEN: "x"}, ""),
        # It could be from an account that is billed by use.
        ('{"loggedIn": true, "authMethod": "oauth_token"}', 0, {}, "says: oauth_token"),
        ('{"loggedIn": true, "authMethod": "api_key"}', 0, {TOKEN: "x"}, "says: api_key"),
        ('{"loggedIn": true, "authMethod": "api_key_helper"}', 0, {}, "says: api_key_helper"),
        ('{"loggedIn": true, "authMethod": "third_party"}', 0, {}, "says: third_party"),
        ('{"loggedIn": true, "authMethod": "none"}', 0, {}, "says: none"),
        ('{"loggedIn": true, "authMethod": "a-secret"}', 0, {}, "says: nothing that is known here"),
        # An answer counts only whole: a kind, "logged in", and an end without an error.
        ('{"loggedIn": true}', 0, {}, "says: nothing that is known here"),
        ('{"authMethod": "claude.ai"}', 0, {}, "says: not logged in"),
        ('{"loggedIn": false, "authMethod": "claude.ai"}', 0, {}, "says: not logged in"),
        ('{"loggedIn": "true", "authMethod": "claude.ai"}', 0, {}, "says: not logged in"),
        (GOOD, 1, {}, "says: claude.ai, and ends with 1"),
        (GOOD[:-1], 0, {}, "says: nothing that can be read"),
        ("Logged in!", 0, {}, "says: nothing that can be read"),
        (GOOD + " " * 70_000, 0, {}, "says: nothing that is known here"),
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
    body = f"assert sys.argv[1:] == ['login', 'status']\nsys.stderr.write({prints!r})\nsys.exit({code})"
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


def with_login(program: Path, said: str) -> None:
    """``said`` is Python, for what stands in place of the kind."""
    text = program.read_text()
    assert text.count('"authMethod": "claude.ai"') == 1
    program.write_text(text.replace('"authMethod": "claude.ai"', f'"authMethod": {said}'))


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


@pytest.mark.parametrize(
    ("after", "why"),
    [("api_key", "says: api_key"), ("oauth_token", "claude.ai, then oauth_token")],
)
def test_a_login_that_changes_makes_the_run_invalid(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: str, why: str
) -> None:
    monkeypatch.setenv(TOKEN, "of-a-plan")
    assert runner.host
    mine = replace(runner, host=replace(runner.host, pass_secrets=(TOKEN,)))
    marker = "os.path.exists(os.environ['CONTROL'] + '/started')"
    with_login(tmp_path / "bin/claude", f"{after!r} if {marker} else 'claude.ai'")
    monkeypatch.setenv("AGENT", f"open(os.environ['CONTROL'] + '/started', 'w')\n{SOLVE}")
    row = mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    assert (row.outcome, row.effective.login) == (Outcome.INVALID, "unknown")
    assert why in row.detail


def test_a_session_that_the_clock_stopped_is_no_loss_on_another_login(trial: Trial) -> None:
    (trial.root / "bin/codex-login").write_text("Logged in using ChatGPT\nNot logged in")
    protocol = trial.runner.pack.protocol.model_copy(update={"wall_limit_s": 8})
    pack = trial.runner.pack.model_copy(update={"protocol": protocol})
    row = replace(trial, runner=replace(trial.runner, pack=pack)).run("time.sleep(600)")
    assert (row.outcome, row.effective.login) == (Outcome.INVALID, "unknown")


def test_a_judge_with_a_metered_login_is_not_asked(world: World) -> None:
    world.submit(SOLVED)
    (world.root / "control/login").write_text('{"loggedIn": true, "authMethod": "api_key"}')
    with pytest.raises(JudgeRefusedError, match="says: api_key"):
        world.judge()
    assert not world.calls


def test_a_judge_is_asked_for_its_login_around_every_session(world: World) -> None:
    world.submit(SOLVED)
    metered = GOOD.replace("claude.ai", "api_key")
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


# --- What only the operator says ----------------------------------------------------------

AGY = """
import json, os, sys
if sys.argv[1] == "--version":
    print("1.6.5")
    sys.exit()
open(os.environ["CONTROL"] + "/started", "w").close()
exec(os.environ["AGENT"])
print(json.dumps({"status": "SUCCESS", "usage": {}}))
"""


@pytest.fixture
def gem(trial: Trial, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Trial:
    install(tmp_path / "bin/agy", AGY)
    monkeypatch.setitem(ADAPTERS, Harness.ANTIGRAVITY, AssumeProven(ADAPTERS[Harness.ANTIGRAVITY]))
    about = trial.runner.pack.model_dump(mode="json", by_alias=True)
    about["arms"] = [*about["arms"], {"id": "gem", "harness": "antigravity", "model": "gemini-x"}]
    return replace(trial, runner=replace(trial.runner, pack=Pack.model_validate(about)))


def test_an_unknown_login_is_refused_before_any_session(gem: Trial) -> None:
    said = run_main(gem)
    assert "antigravity does not say which kind of login it has" in said
    assert "--stated-plan 'antigravity=NAME OF THE PLAN'" in said
    assert not (gem.runner.out / "trials").exists()
    with pytest.raises(SandboxError, match="does not say which kind"):
        gem.runner.run_trial(gem.runner.pack.tasks[0], gem.runner.pack.arms[2], 1)
    assert not (gem.root / "control/started").exists()


def test_the_page_tells_what_was_checked_from_what_was_stated(gem: Trial) -> None:
    host, task = gem.runner.host, gem.runner.pack.tasks[0]
    assert host
    mine = replace(
        gem.runner, host=replace(host, stated_plans=(logins.stated("antigravity=AI Pro"),))
    )
    gem.monkeypatch.setenv("AGENT", SOLVE)
    rows = [mine.run_trial(task, arm, 1) for arm in mine.pack.arms]
    assert [r.outcome for r in rows] == [Outcome.RESOLVED] * 3, [r.detail for r in rows]
    found = [(r.effective.login, r.effective.stated_plan) for r in rows]
    assert found == [("plan checked", ""), ("plan checked", ""), ("plan stated", "AI Pro")]
    page = render(mine.pack, rows)
    assert "**Only the operator says that gem ran on a coding plan**: AI Pro." in page
    assert page.count("Only the operator says") == 1
    assert "older rules" not in page


@pytest.mark.parametrize(
    ("given", "why"),
    [
        ("antigravity", "takes HARNESS=PLAN"),
        ("antigravity=", "takes HARNESS=PLAN"),
        ("antigravity=hunter2_hunter2", "takes HARNESS=PLAN"),
        ("antigravity=" + "hunter2" * 5, "takes HARNESS=PLAN"),
        ("hunter2=Pro", "takes HARNESS=PLAN"),
        ("claude=Max", "claude says itself which login it has"),
        ("codex=Pro", "codex says itself which login it has"),
    ],
)
def test_what_can_be_checked_cannot_be_stated(trial: Trial, given: str, why: str) -> None:
    said = run_main(trial, "--stated-plan", given)
    assert why in said
    assert "hunter2" not in said


# --- What was checked under other rules ---------------------------------------------------


def test_a_run_under_older_rules_is_shown_as_one(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.effective.rules == evidence.RULES
    about = row.model_dump(mode="json", by_alias=True)
    for new in ("login", "stated_plan", "rules"):
        del about["effective"][new]
    old = Row.model_validate(about)
    page = render(runner.pack, [old])
    assert f"- **{old.arm} was checked under older rules (version 0" in page
    assert f"Nobody knows whether {old.arm} was logged in" in page


# --- Login files --------------------------------------------------------------------------

SECRET = "hunter2-the-login"
FILES = (
    ".claude/.credentials.json",
    ".config/anthropic/configs/default.json",
    ".codex/auth.json",
    ".gemini/antigravity-cli/some-token",
)


def a_home(root: Path) -> Path:
    home = root / "agent-home"
    for name in (*FILES, ".gemini/antigravity-cli/settings.json", ".gitconfig"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text(SECRET if name in FILES else "a setting")
    # A second name for a login is one too.
    (home / "again").symlink_to(home / FILES[0])
    return home


def test_a_login_is_in_no_fingerprint_and_every_setting_is(tmp_path: Path) -> None:
    home = a_home(tmp_path)
    host = Host(Unprotected(), home=home)
    before = host.describe()
    for name in FILES:
        assert name in before
        (home / name).write_text("renewed")
        (home / name).chmod(0o600)
        assert host.describe() == before, name
    for name in (".gemini/antigravity-cli/settings.json", ".gitconfig"):
        (home / name).write_text("another")
        assert host.describe() != before, name
        (home / name).write_text("a setting")
    (home / FILES[0]).unlink()
    assert host.describe() != before


def test_the_contents_of_a_login_are_never_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = a_home(tmp_path)
    read: list[Path] = []
    digest = bundle._digest
    monkeypatch.setattr(bundle, "_digest", lambda path: read.append(path) or digest(path))
    Host(Unprotected(), home=home).describe()
    assert sorted(path.name for path in read) == [".gitconfig", "settings.json"]


@pytest.mark.parametrize("ends", ["well", "badly"])
def test_a_trial_leaves_no_login_behind(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ends: str
) -> None:
    home = a_home(tmp_path)
    assert runner.host
    mine = replace(runner, host=replace(runner.host, home=home))
    # Of a trial that was interrupted.
    old = mine.out / "trials/an-old-one/home/.codex"
    copies = f"""
home = os.environ["HOME"]
assert open(home + "/{FILES[0]}").read() == {SECRET!r}
os.makedirs(home + "/deep/er")
open(home + "/deep/er/copy", "w").write({SECRET!r})
os.symlink({str(home)!r}, home + "/outside")
os.chmod(home + "/deep/er", 0)
os.chmod(home + "/deep", 0)
os.makedirs({str(old)!r})
open({str(old / "auth.json")!r}, "w").write({SECRET!r})
{SOLVE}
"""
    monkeypatch.setenv("AGENT", copies)
    if ends == "badly":
        monkeypatch.setattr(harness, "_session", lambda *_: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    else:
        row = mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
        assert row.outcome is Outcome.RESOLVED, row.detail
    left = [path for path in mine.out.rglob("*") if path.is_file()]
    assert left
    assert not [path for path in left if SECRET.encode() in path.read_bytes()]
    # Only the copy is gone, also where a link of the agent leads to the real one.
    assert all((home / name).read_text() == SECRET for name in FILES)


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
    mine = with_instructions(runner, MOST_INSTRUCTIONS + 1, name)
    with pytest.raises(UnusableTaskError, match=r"AGENTS\.md has 24001 bytes"):
        mine.prepare(mine.pack.tasks[0])
    # Nothing was built for it either.
    assert not list((tmp_path / "control").iterdir())


def test_instructions_that_reach_every_arm_are_fine(runner: Runner) -> None:
    mine = with_instructions(runner, MOST_INSTRUCTIONS)
    mine.prepare(mine.pack.tasks[0])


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
