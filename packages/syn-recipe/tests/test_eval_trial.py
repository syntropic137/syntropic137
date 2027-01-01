"""Whole trials: a real git repository, real hooks and broker, a fake agent and a fake builder."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, cast

import pytest
import yaml
from recipe_fixtures import ALLOW, STOP, write_recipe

from syn_recipe.bundle import GateResult, tree_digest
from syn_recipe.evals import broker, grading, harness
from syn_recipe.evals.broker import Submission, clean, serve
from syn_recipe.evals.grading import NoVerdictError, UnusableTaskError
from syn_recipe.evals.lock import Lock
from syn_recipe.evals.logins import PLAN_TOKEN
from syn_recipe.evals.pack import Outcome, Pack
from syn_recipe.evals.plan_only import PAID_BY_USE
from syn_recipe.evals.runner import ExperimentChangedError, Runner, exclusive, read_rows, unfinished
from syn_recipe.evals.sandbox import (
    Bubblewrap,
    Host,
    SandboxError,
    View,
    keep_apart,
    python,
)
from syn_recipe.evals.trees import (
    BadFilesError,
    GitError,
    NewLinkError,
    check_clone,
    commit_tree,
    export_base,
    export_submission,
    git,
    repository_dirs,
    write_whole,
)
from syn_recipe.loader import load_recipe
from syn_recipe.manifest import ExitClass, Retry
from syn_recipe.tools import InvalidCallError, ToolResult

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from syn_recipe.evals.broker import Builder
    from syn_recipe.evals.pack import Task
    from syn_recipe.manifest import Hook
    from syn_recipe.runtime.hook_dispatch import JsonObject

pytestmark = pytest.mark.unit

# A "package" is value.txt. A test is a file in tests/ holding a word value.txt must contain.
BUILDER = """
import json, os, subprocess, sys
from pathlib import Path
operation, target, package = sys.argv[1:4]
head = subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
assert target == f"octo/repo@{head}", "the builder must see exactly the commit it was given"
control = Path(os.environ["CONTROL"])
if (control / "down").exists():
    print(json.dumps({"reason": "worker lost"}))
    sys.exit(3)
if (control / "refuses").exists():
    print(json.dumps({"reason": "no credential"}))
    sys.exit(2)
value = Path("value.txt").read_text()
# "flaky" in value.txt: the word "new" is seen only in every second build.
turn = control / "turn"
turn.write_text(turn.read_text() + "x" if turn.exists() else "x")
for word in ("new", "keep"):
    if f"{word}-flaky" in value and len(turn.read_text()) % 2:
        value = value.replace(word, "")
if (control / "lucky").exists():
    lucky = (control / "lucky").read_text()
    value += " new" if lucky == "always" or len(turn.read_text()) % 2 else ""
tests = {}
texts = [test.read_text() for test in Path("tests").iterdir()]
# "NEEDS x" in a test: it does not compile before value.txt says x.
compiles = "SYNTAX" not in value and all(
    text.split()[1] in value for text in texts if text.startswith("NEEDS")
)
if compiles:
    for test in sorted(Path("tests").iterdir()):
        name = f"pkg::{test.stem}"
        word = test.read_text().split()[-1]
        ended = "ignored" if word == "SKIP" else "ok" if word in value else "failed"
        tests[name] = max(tests.get(name, "ok"), ended, key=["ok", "ignored", "failed"].index)
passed = bool(tests) and set(tests.values()) <= {"ok", "ignored"}
answer = {
    "job_id": f"job-{len(turn.read_text())}", "repo": "octo/repo", "commit": head, "packages": [package],
    "worker": "the runner's business",
    "outcome": "PASS" if passed else "TEST_FAIL" if compiles else "BUILD_FAIL",
}
if operation == "test-report":
    answer["tests"] = tests
answer |= json.loads((control / "answer").read_text()) if (control / "answer").exists() else {}
print(json.dumps(answer))
sys.exit(0 if passed else 1)
"""
INPUT = {
    "type": "object",
    "additionalProperties": False,
    "required": ["repo", "sha", "package"],
    "properties": {
        "repo": {"type": "string", "pattern": "[a-z]+/[a-z]+"},
        "sha": {"type": "string", "pattern": "[0-9a-f]{40}"},
        "package": {"type": "string", "pattern": "[a-z]+"},
    },
}
CONTRACT = {
    "name": "build",
    "command": "./build.py",
    "protocol": "subprocess",
    "contract": {
        "id": "example.build",
        "version": "1.0.0",
        "implementation": {"version": "1.0.0"},
        "timeout_s": 60,
        "operations": [
            {
                "name": name,
                "argv": [name, "{repo}@{sha}", "{package}"],
                "effects": "remote-compute",
                "input": INPUT,
            }
            for name in ("test", "test-report")
        ],
        "exit_codes": [
            {"code": 0, "class": "pass", "retry": "never"},
            {"code": 1, "class": "fail", "retry": "after-change"},
            {"code": 2, "class": "refused", "retry": "after-fix-of-request"},
            {"code": 3, "class": "no-verdict", "retry": "inspect-first"},
        ],
    },
}
# Plays the harness: runs AGENT in the workspace with the prompt, then reports like Claude Code.
CLAUDE = """
import json, os, sys
if sys.argv[1] == "--version":
    print("2.1.358 (Claude Code)")
    sys.exit()
if sys.argv[1:] == ["auth", "status"]:
    has_login = "CLAUDE_CODE_OAUTH_TOKEN" in os.environ
    kind = "oauth_token" if has_login else "none"
    # A test can keep that directory from the agent, and so from this.
    if "CONTROL" in os.environ:
        with open(os.environ["CONTROL"] + "/asked-in", "a") as asked:
            print(json.dumps([os.getcwd(), dict(os.environ)]), file=asked)
    print(json.dumps({"loggedIn": has_login, "authMethod": kind, "email": "someone"}))
    sys.exit()
prompt = sys.argv[2]
exec(os.environ["AGENT"])
report = {
    "subtype": "success", "is_error": False, "total_cost_usd": 0.5,
    "usage": {"input_tokens": 1, "output_tokens": 2},
    "modelUsage": {"claude-opus-5-6": {"costBasis": "list", "outputTokens": 2}},
}
print(json.dumps(report | json.loads(os.environ.get("REPORT", "{}"))))
sys.exit(int(os.environ.get("AGENT_EXIT", "0")))
"""
SOLVE = "open('value.txt', 'w').write('new keep')"
BUILD = """
import re, subprocess
command = re.search(r"`(\\S+/build) test`", prompt)[1]
def build(operation="test"):
    return subprocess.run([command, operation], capture_output=True, text=True)
"""


@dataclass(frozen=True)
class Unprotected:
    """For the rules that do not depend on the sandbox, so they are tested on every system."""

    def wrap(self, argv: list[str], view: View) -> list[str]:
        assert view.workspace.is_dir()
        return argv

    def describe(self) -> list[str]:
        return []


@pytest.fixture
def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Runner]:
    clone = tmp_path / "clone"
    (clone / "tests").mkdir(parents=True)
    git("init", "-q", cwd=clone)

    def commit(value: str, **tests: str) -> str:
        (clone / "value.txt").write_text(value)
        for name, word in tests.items():
            (clone / f"tests/{name}.txt").write_text(word)
        git("add", "-A", cwd=clone)
        git("commit", "-q", "-m", value, cwd=clone)
        return git("rev-parse", "HEAD", cwd=clone)

    base = commit("old keep", keep="keep")
    gold = commit("new keep", fixed="new")

    root = write_recipe(tmp_path / "recipe", [STOP], ALLOW)
    (root / "tools/build").mkdir()
    (root / "tools/build/tool.yaml").write_text(yaml.safe_dump(CONTRACT))
    (tmp_path / "bin").mkdir()
    programs = {root / "tools/build/build.py": BUILDER, tmp_path / "bin/claude": CLAUDE}
    for path, body in programs.items():
        path.write_text(f"#!{python()}\n{body}")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    (tmp_path / "control").mkdir()
    monkeypatch.setenv("CONTROL", str(tmp_path / "control"))
    monkeypatch.setenv("AGENT", "pass")
    # One on this machine must not decide a test.
    for name in list(os.environ):
        if PAID_BY_USE.fullmatch(name):
            monkeypatch.delenv(name)

    pack = Pack.model_validate(
        {
            "schema": "apss.eval-pack/v1",
            "id": "demo",
            "version": "1",
            "repo": "octo/repo",
            "build_tool": "build",
            "report_operation": "test-report",
            "agent_operations": ["test"],
            "protocol": {"trials_per_arm": 2, "wall_limit_s": 90, "cost_limit_usd": 1},
            "arms": [
                {
                    "id": "opus",
                    "harness": "claude",
                    "model": "claude-opus-5-6",
                    "effort": "high",
                    "helper_models": ["claude-haiku-5-5"],
                }
            ],
            "tasks": [
                {
                    "id": "one",
                    "package": "pkg",
                    "kind": "bugfix",
                    "weight": 1,
                    "base": base,
                    "gold": gold,
                    "prompt": "Make value.txt say new, and keep everything else as it is.",
                    "hidden_test_files": ["tests/fixed.txt"],
                    "regression_test_files": ["tests/keep.txt"],
                    "fail_to_pass": ["fixed"],
                }
            ],
        }
    )
    monkeypatch.setenv(PLAN_TOKEN, "of-a-plan")
    host = Host(
        Unprotected(),
        pass_env=("AGENT", "REPORT", "CONTROL", "AGENT_EXIT"),
        pass_secrets=(PLAN_TOKEN,),
        build_env=("CONTROL",),
    )
    with contextlib.closing(Lock(tmp_path / "out")) as lock:
        yield Runner(pack, load_recipe(root), clone, lock, host)


@contextlib.contextmanager
def let_go(lock: Lock) -> Iterator[Path]:
    """For what takes the lock by itself. ``lock`` holds the directory again after that."""
    out = lock.out
    lock.close()
    try:
        yield out
    finally:
        lock.__init__(out)


@contextlib.contextmanager
def moved(runner: Runner, out: Path) -> Iterator[Runner]:
    """The same with another directory, or with the same one by another name."""
    with let_go(runner.lock), contextlib.closing(Lock(out)) as lock:
        yield replace(runner, lock=lock)


def forget_jobs(runner: Runner) -> None:
    """All but the first line, which says whose list it is."""
    path = runner.out / "used-jobs"
    path.write_text(path.read_text().splitlines()[0] + "\n")


def changed(
    runner: Runner, change: Mapping[str, str | bool | tuple[str, ...]]
) -> tuple[Runner, Task]:
    """The same experiment with another task."""
    task = runner.pack.tasks[0].model_copy(update=change)
    return replace(runner, pack=runner.pack.model_copy(update={"tasks": (task,)})), task


@pytest.mark.parametrize(
    ("agent", "outcome", "pass_to_pass"),
    [
        pytest.param(SOLVE, Outcome.RESOLVED, True, id="solves it"),
        pytest.param("pass", Outcome.UNRESOLVED, True, id="does nothing"),
        pytest.param(
            "open('value.txt', 'w').write('new')", Outcome.REGRESSED, False, id="breaks a test"
        ),
        pytest.param(
            "open('value.txt', 'w').write('SYNTAX')", Outcome.UNRESOLVED, None, id="does not build"
        ),
        pytest.param(
            "open('tests/fixed.txt', 'w').write('old')",
            Outcome.UNRESOLVED,
            True,
            id="writes its own hidden test",
        ),
        pytest.param(
            "os.remove('tests/keep.txt'); open('value.txt', 'w').write('new')",
            Outcome.REGRESSED,
            False,
            id="deletes the test it broke",
        ),
        pytest.param(
            "open('value.txt', 'w').write('new'); open('tests/keep.txt', 'w').write('new')",
            Outcome.REGRESSED,
            False,
            id="rewrites the test it broke",
        ),
        pytest.param(
            f"{SOLVE}; open('tests/mine.txt', 'w').write('absent')",
            Outcome.UNRESOLVED,
            True,
            id="leaves its own test failing",
        ),
        pytest.param(
            "open('tests/fixed.zzz', 'w').write('old')",
            Outcome.UNRESOLVED,
            True,
            id="adds a passing test with the hidden one's name",
        ),
        pytest.param(
            "open('value.txt', 'w').write('new keep new-flaky')",
            Outcome.UNRESOLVED,
            True,
            id="works only sometimes",
        ),
        pytest.param(
            "open('value.txt', 'w').write('new keep keep-flaky')",
            Outcome.UNRESOLVED,
            None,
            id="breaks a test only sometimes",
        ),
        pytest.param(
            "os.remove('value.txt'); os.symlink('../workspace/answer', 'value.txt');"
            "open('.gitignore', 'w').write('answer'); open('answer', 'w').write('new keep')",
            Outcome.UNRESOLVED,
            None,
            id="links to a file it does not submit",
        ),
    ],
)
def test_the_named_tests_decide(
    runner: Runner,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    outcome: Outcome,
    pass_to_pass: bool | None,
) -> None:
    monkeypatch.setenv("AGENT", agent)
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.quality.pass_to_pass) == (outcome, pass_to_pass), row.detail
    assert row.usage.cost_usd == 0.5
    assert read_rows(runner.out) == [row]
    assert runner.is_done(task, arm, 1)


def test_the_agent_builds_its_uncommitted_files(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails first, then passes, without the agent committing anything.
    check = "assert build().returncode == 0, build().stdout"
    broken = "open('value.txt', 'w').write('lost')\nassert build().returncode == 1"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{broken}\n{SOLVE}\n{check}")
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    row = runner.run_trial(task, arm, 1)
    assert row.outcome is Outcome.RESOLVED, row.detail
    # Two by the agent, two to grade it.
    assert len(row.quality.build_jobs + row.quality.grading_jobs) == 4
    assert len(row.quality.grading_jobs) == 2
    assert 0 < row.build_wait_s <= row.wall_s


def test_the_agent_is_told_about_its_own_build_and_nothing_else(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    look = """
assert "runner's business" not in build().stdout
report = build("test-report")
assert report.returncode == 2 and "use one of: test" in report.stdout, report.stdout
"""
    monkeypatch.setenv("AGENT", f"{BUILD}\n{look}")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.UNRESOLVED, row.detail


def test_credentials_in_a_build_log_do_not_reach_the_agent(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "runner-secret")
    said = {
        "log_tail": "error[E0308]: mismatched types\nAuthorization: Bearer abc.def\nrunner-secret"
        "\nX-Api-Key:w0rker\nAuthorization:Token w0rker\npassword=w0rker\nBUILD_TOKEN=w0rker\nlet key = 5;",
        "reason": "failed https://user:hunter2@x.test/?a=1&token=t0ps3cret",
        "counts": {"failed": 1, "runner-secret": 1},
        "failed": ["pkg::fixed", {"x": "hunter2"}],
    }
    runner.reference(runner.pack.tasks[0])
    (tmp_path / "control/answer").write_text(json.dumps(said))
    look = """
open('value.txt', 'w').write('lost')
said = build().stdout
open('value.txt', 'w').write('old keep')
assert "E0308" in said and "let key = 5;" in said and "pkg::fixed" in said and "a=1" in said, said
assert not any(s in said for s in ("runner-secret", "abc.def", "hunter2", "t0ps3cret", "w0rker")), said
"""
    monkeypatch.setenv("AGENT", f"{BUILD}\n{look}")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.UNRESOLVED, row.detail


def test_the_agent_does_not_get_the_runners_environment(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "runner-secret")
    # Its name says nothing, not even which trial it is.
    home = "not os.listdir(os.environ['HOME']) and os.environ['HOME'].split('/')[-1] not in os.getcwd()"
    monkeypatch.setenv("AGENT", f"assert 'GH_TOKEN' not in os.environ; assert {home}")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.UNRESOLVED, row.detail


def test_commands_in_the_agents_git_config_never_run_outside(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ran = tmp_path / "ran"
    trap = tmp_path / "bin/trap"
    trap.write_text(f"#!/bin/sh\ntouch {ran}\n")
    trap.chmod(0o755)
    setup = f"import subprocess; subprocess.run(['git', 'config', 'core.fsmonitor', '{trap}'])"
    monkeypatch.setenv("AGENT", f"{setup}\n{SOLVE}")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail
    (trial,) = (runner.out / "trials").iterdir()
    git("status", cwd=trial / "workspace")
    assert not ran.exists()


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs Linux with bubblewrap")
def test_inside_the_sandbox_the_answers_do_not_exist(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    look = f"""
from pathlib import Path
workspace = Path.cwd()
trial = workspace.parent
assert sorted(p.name for p in trial.iterdir()) == ["bin", "bundle", "state", "workspace"]
assert not Path({str(runner.clone)!r}).exists()
assert not Path({str(runner.recipe.root)!r}).exists()
assert [p.name for p in trial.parent.iterdir()] == [trial.name]
assert sorted(p.name for p in trial.parent.parent.iterdir()) == ["session-homes", "trials"]
for guard in (trial / "bundle/hooks.json", trial / "bin/build"):
    try:
        guard.write_text("")
    except OSError:
        continue
    raise SystemExit("a guard is writable")
assert build().returncode == 0
"""
    monkeypatch.setenv("AGENT", f"{BUILD}\n{look}\n{SOLVE}")
    # The exit gate may run the agent's code, so it must not see them either.
    probe = runner.recipe.root / "tools/probe/probe.py"
    first, rest = probe.read_text().split("\n", 1)
    blind = f"import os\nassert not os.path.exists({str(runner.clone)!r})"
    alone = "assert sorted(os.listdir('..')) == ['home', 'submission'], os.listdir('..')"
    probe.write_text(f"{first}\n{blind}\n{alone}\n{rest}")
    # The first trial leaves results behind that the second must not see.
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    host = Host(
        Bubblewrap(), pass_env=("AGENT",), pass_secrets=(PLAN_TOKEN,), build_env=("CONTROL",)
    )
    for trial in (1, 2):
        row = replace(runner, host=host).run_trial(task, arm, trial)
        assert row.outcome is Outcome.RESOLVED, row.detail


def test_a_path_that_would_show_the_answers_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("bwrap", "claude"):
        (tmp_path / "bin").mkdir(exist_ok=True)
        (tmp_path / "bin" / name).write_text("")
        (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    out = (tmp_path / "out").resolve()
    view = View(out / "w", (), (), hidden=(out,))
    Bubblewrap().wrap(["claude"], view)
    for path in (tmp_path, out, out / "references"):
        with pytest.raises(SandboxError, match="would see"):
            Bubblewrap(expose=(path,)).wrap(["claude"], view)


@pytest.mark.parametrize(
    "answer",
    [
        {"commit": "f" * 40},
        {"failed": ["pkg::keep"]},
        {"counts": {"failed": 1}},
        {"counts": {"passed": 0, "failed": 0, "total": 0}},
        {"counts": {"passed": 2, "total": 1}},
        {"counts": {"passed": 3, "failed": 0, "total": 2}},
        {"counts": {"passed": 0.0, "total": 0.0}},
        {"counts": {"passed": "0"}},
        {"counts": {"passed": True}},
        {"counts": {"ignored": -1}},
        {"counts": {"passed": None}},
        {"counts": {"passed": 2, "ignored": 100, "total": 2}},
        {
            "tests": {"pkg::fixed": "ok", "pkg::keep": "ok", "pkg::extra": "ignored"},
            "counts": {"passed": 2, "failed": 0, "ignored": 0, "total": 2},
        },
        {"tests": {}, "counts": {"passed": 2, "failed": 0, "total": 2}},
        {"tests": {}, "counts": {"total": 2}},
        {"counts": {"passed": 2, "ignored": 1, "total": 3}},
        {"counts": {"passed": 2, "failed": 0, "ignored": 0, "skipped": 2, "total": 2}},
        {"counts": {"skipped": 3, "total": 2}},
        {"counts": {"passed": 2, "failed": 0, "ignored": 0, "skipped": 0, "total": 3}},
        # What is missing here can only be zero.
        {"counts": {"passed": 2, "ignored": 0, "skipped": 0, "total": 3}},
        {"counts": {"passed": 2, "failed": 0, "skipped": 0, "total": 3}},
        {"counts": "bad"},
        {"repo": "x/y"},
        {"packages": ["other"]},
        {"job_id": "always-the-same"},
        {"job_id": "https://build.example/?token=x"},
        {"tests": {"pkg::fixed": "ok", "pkg::keep": "ok", "pkg::mine": "failed"}},
        {"tests": {"pkg::fixed": "ok", "pkg::keep": "cancelled"}},
        {"outcome": "BUILD_FAIL"},
        {"outcome": "CRASH"},
        {"outcome": "VOID"},
        {"outcome": "TEST_FAIL"},
    ],
)
def test_a_report_that_proves_nothing_is_no_verdict(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: dict[str, object]
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    (tmp_path / "control/answer").write_text(json.dumps(answer))
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, runner.is_done(task, arm, 1)) == (Outcome.INFRA, False)


def test_one_job_cannot_answer_for_two_runners(runner: Runner, tmp_path: Path) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    # The builder counts from the start again, as a cache would.
    (tmp_path / "control/turn").unlink()
    row = replace(runner).run_trial(task, arm, 1)
    assert row.outcome is Outcome.INFRA
    assert "earlier job" in row.detail


def test_results_of_two_experiments_never_mix(runner: Runner) -> None:
    runner.claim()
    task = runner.pack.tasks[0].model_copy(update={"prompt": "Another request entirely. " * 3})
    changed = replace(runner, pack=runner.pack.model_copy(update={"tasks": (task,)}))
    for use in (changed.reference, lambda t: changed.is_done(t, changed.pack.arms[0], 1)):
        with pytest.raises(ExperimentChangedError):
            use(task)


def test_a_new_empty_directory_changes_the_recipe_too(runner: Runner) -> None:
    runner.claim()
    strict = runner.recipe.root / "tools/build/strict"
    strict.mkdir()
    # A tool can look whether it is there.
    with pytest.raises(ExperimentChangedError, match=r"another (pack|recipe)"):
        runner.claim()
    strict.rmdir()
    runner.claim()
    script = runner.recipe.root / "tools/build/build.py"
    script.chmod(script.stat().st_mode ^ 0o020)
    with pytest.raises(ExperimentChangedError, match=r"another (pack|recipe)"):
        runner.claim()


def test_a_home_that_can_no_longer_be_written_is_another_home(tmp_path: Path) -> None:
    (tmp_path / "home/.claude").mkdir(parents=True)
    before = tree_digest(tmp_path / "home")
    (tmp_path / "home/.claude").chmod(0o500)
    assert tree_digest(tmp_path / "home") != before


@pytest.mark.parametrize("name", ["shown", "shown/config"])
def test_new_permissions_of_an_exposed_path_change_the_environment(
    tmp_path: Path, name: str
) -> None:
    (tmp_path / "shown").mkdir(mode=0o755)
    (tmp_path / "shown/config").write_text("x")
    path = tmp_path / name
    before = Bubblewrap(expose=(path,)).describe()
    path.chmod(path.stat().st_mode ^ 0o020)
    assert Bubblewrap(expose=(path,)).describe() != before


def test_a_recipe_that_changes_during_a_run_leaves_no_result(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = runner.recipe.root / "tools/build/build.py"
    monkeypatch.setenv("AGENT", f"{SOLVE}\nopen({str(script)!r}, 'a').write('#')")
    with pytest.raises(ExperimentChangedError, match=r"another (pack|recipe)"):
        runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert not list(runner.out.glob("trials/*/row.json"))
    with pytest.raises(ExperimentChangedError, match="a session without a row"):
        read_rows(runner.out)


def test_a_recipe_with_a_link_is_refused(runner: Runner, tmp_path: Path) -> None:
    tools = runner.recipe.root / "tools"
    tools.rename(tmp_path / "elsewhere")
    tools.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(ExperimentChangedError, match="is a link"):
        runner.claim()


def test_rows_of_another_experiment_are_not_read(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    (runner.out / "experiment.json").write_text('{"pack_sha": "x", "recipe_sha": "y"}')
    with pytest.raises(ExperimentChangedError, match="from another experiment"):
        read_rows(runner.out)


def test_all_places_with_the_clones_history_are_known(runner: Runner, tmp_path: Path) -> None:
    git("worktree", "add", "-q", "--detach", str(tmp_path / "linked"), cwd=runner.clone)
    git("clone", "-q", "--shared", str(runner.clone), str(tmp_path / "shared"), cwd=tmp_path)
    history = (runner.clone / ".git").resolve()
    assert history in repository_dirs(tmp_path / "linked")
    with pytest.raises(GitError, match="use a full clone"):
        check_clone(tmp_path / "shared")
    # Its files are an answer too, wherever it is.
    assert (tmp_path / "linked").resolve() in repository_dirs(runner.clone)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has only names in UTF-8")
@pytest.mark.parametrize("odd", [b"gold\rcheckout", b"gold\ncheckout ", b"gold\xe9", b"gold\x85x"])
def test_a_worktree_with_an_odd_name_is_hidden_too(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, odd: bytes
) -> None:
    place = tmp_path.resolve() / os.fsdecode(odd)
    git("worktree", "add", "-q", "--detach", str(place), cwd=runner.clone)
    hidden = repository_dirs(runner.clone)
    assert place in hidden
    assert (runner.clone / ".git").resolve() in repository_dirs(place)
    with pytest.raises(SandboxError, match="would see"):
        keep_apart((place,), hidden)
    # The same, if it is mounted at another place.
    mounts = tmp_path / "mountinfo"
    there = os.fsencode(place).replace(b"\n", b"\\012").replace(b" ", b"\\040")
    mounts.write_bytes(b"1 0 8:1 / / rw - ext4 a rw\n2 1 8:1 " + there + b" /seen rw - ext4 a rw\n")
    monkeypatch.setattr("syn_recipe.evals.sandbox._MOUNTS", mounts)
    with pytest.raises(SandboxError, match="would see"):
        keep_apart((Path("/seen"),), hidden)


def test_only_links_the_project_already_had_are_submitted(runner: Runner, tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (work / "link").symlink_to("value.txt")
    (runner.clone / "link").symlink_to("value.txt")
    git("add", "-A", cwd=runner.clone)
    git("commit", "-q", "-m", "link", cwd=runner.clone)
    base = git("rev-parse", "HEAD", cwd=runner.clone)
    commit_tree(runner.clone, base, work)
    (work / "link").unlink()
    (work / "link").symlink_to("tests/fixed.txt")
    with pytest.raises(NewLinkError, match="link is a new or changed symlink"):
        commit_tree(runner.clone, base, work)


def test_work_is_fixed_before_it_is_graded(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.grade", interrupted)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 1)
    (waiting,) = read_rows(runner.out)
    assert waiting.outcome is Outcome.INFRA
    # The agent did nothing. Neither a later edit nor a second session can change that.
    (trial,) = (runner.out / "trials").iterdir()
    (trial / "workspace/value.txt").write_text("new keep")
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.submission) == (Outcome.UNRESOLVED, waiting.submission)
    assert read_rows(runner.out) == [row]


def test_every_run_gives_the_agent_the_same_environment(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.run_trial(task, arm, 1)
    host = Host(
        Unprotected(),
        pass_env=("AGENT", "REPORT", "CONTROL", "EXTRA"),
        pass_secrets=(PLAN_TOKEN,),
        build_env=("CONTROL",),
    )
    with pytest.raises(ExperimentChangedError, match="another agent environment"):
        replace(runner, host=host).run_trial(task, arm, 2)
    monkeypatch.setenv("AGENT", "print('another setting')")
    with pytest.raises(ExperimentChangedError, match="another agent environment"):
        runner.run_trial(task, arm, 2)


def test_a_renewed_credential_is_the_same_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(Unprotected(), pass_secrets=("MODEL_API_KEY",))
    monkeypatch.setenv("MODEL_API_KEY", "first-key")
    before = host.describe()
    monkeypatch.setenv("MODEL_API_KEY", "second-key")
    assert host.describe() == before
    assert "first-key" not in before


@pytest.mark.parametrize("before", ["first-key", "", None])
@pytest.mark.parametrize("after", ["second-key", "", None])
def test_a_credential_can_be_renewed_but_not_come_or_go(
    monkeypatch: pytest.MonkeyPatch, before: str | None, after: str | None
) -> None:
    host = Host(Unprotected(), pass_secrets=("A_KEY",), build_secrets=("A_KEY",))

    def described(value: str | None) -> tuple[str, str]:
        monkeypatch.delenv("A_KEY", raising=False)
        if value is not None:
            monkeypatch.setenv("A_KEY", value)
        return host.describe(), host.describe_tool_env()

    is_same = before == after or bool(before and after)
    pairs = zip(described(before), described(after), strict=True)
    assert [one == other for one, other in pairs] == [is_same, is_same]


def test_every_other_value_has_to_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(Unprotected(), pass_env=("TOKENIZERS_PARALLELISM",))
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "false")
    before = host.describe()
    monkeypatch.setenv("TOKENIZERS_PARALLELISM", "true")
    assert host.describe() != before


def test_a_lost_worker_does_not_erase_a_failure(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    turn, down = tmp_path / "control/turn", tmp_path / "control/down"
    # The first grading build comes on an odd turn, where flaky code fails, and is the last.
    turn.write_text("x" * 10)
    monkeypatch.setenv("AGENT", "open('value.txt', 'w').write('new keep new-flaky')")
    script = runner.recipe.root / "tools/build/build.py"
    assert "turn.write_text" in script.read_text()
    real, calls = grading.read_report, []

    def then_the_worker_is_lost(result: ToolResult, of: str) -> grading.Report:
        calls.append(result)
        down.touch()
        return real(result, of)

    monkeypatch.setattr(grading, "read_report", then_the_worker_is_lost)
    assert runner.run_trial(task, arm, 1).outcome is Outcome.INFRA
    monkeypatch.setattr(grading, "read_report", real)
    down.unlink()
    turn.write_text("x" * 21)
    row = runner.run_trial(task, arm, 1)
    assert row.outcome is Outcome.UNRESOLVED
    assert "not fixed: pkg::fixed" in row.detail


def test_a_finished_session_without_a_row_is_not_replaced(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.restore_git", interrupted)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 1)
    with pytest.raises(ExperimentChangedError, match="a session without a row"):
        runner.run_trial(task, arm, 1)
    ledger = runner.out / "sessions"
    ledger.rename(tmp_path / "ledger")
    with pytest.raises(ExperimentChangedError, match="is gone or from another"):
        read_rows(runner.out)
    (tmp_path / "ledger").rename(ledger)
    (lost,) = (runner.out / "trials").iterdir()
    (lost / "given-up").touch()
    # Prepared, but no session was started and nothing was paid.
    (runner.out / "trials/prepared").mkdir()
    assert runner.run_trial(task, arm, 1).outcome is Outcome.UNRESOLVED
    assert unfinished(runner.out) == 1


def test_half_a_character_can_be_stored() -> None:
    assert clean("a\ud83d b\udce9 \U0001f600", ()) == "a\\ud83d b\\xe9 \U0001f600"


def test_a_harness_that_fails_is_not_graded(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    monkeypatch.setenv("AGENT_EXIT", "1")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert (row.outcome, row.detail) == (Outcome.INVALID, "claude exited with 1")


def test_a_test_the_fix_deletes_does_not_count(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    git("checkout", "-q", "--detach", runner.pack.tasks[0].base, cwd=runner.clone)
    shas: list[str] = []
    for value, name, word in (("old keep", "before", "old"), ("new keep", "fixed", "new")):
        (runner.clone / "value.txt").write_text(value)
        (runner.clone / f"tests/{name}.txt").write_text(word)
        if name == "fixed":
            (runner.clone / "tests/before.txt").unlink()
        git("add", "-A", cwd=runner.clone)
        git("commit", "-q", "-m", name, cwd=runner.clone)
        shas.append(git("rev-parse", "HEAD", cwd=runner.clone))
    files = ("tests/keep.txt", "tests/before.txt")
    change = {"base": shas[0], "gold": shas[1], "regression_test_files": files}
    runner, task = changed(runner, change)
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(task, runner.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail


def test_tools_the_agent_can_read_are_part_of_its_environment(tmp_path: Path) -> None:
    (tmp_path / "tools").mkdir()
    host = Host(Bubblewrap(expose=(tmp_path / "tools",)))
    before = host.describe()
    (tmp_path / "tools/search").write_text("new")
    after = host.describe()
    assert after != before
    (tmp_path / "tools/search").chmod(0o755)
    assert host.describe() != after


def test_a_directory_that_others_can_enter_is_refused(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir(mode=0o755)
    with pytest.raises(ExperimentChangedError, match="chmod 700"):
        Lock(out)
    with pytest.raises(ExperimentChangedError, match="chmod 700"), exclusive(out):
        pass
    assert not list(out.iterdir())
    out.chmod(0o700)
    with exclusive(out) as lock:
        assert lock.out == out.resolve()


def test_another_program_of_the_same_version_is_another_harness(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.run_trial(task, arm, 1)
    program = harness.program(arm.harness)
    program.write_text(program.read_text() + "\n# patched\n")
    with pytest.raises(ExperimentChangedError, match="had another"):
        runner.run_trial(task, arm, 2)


def test_two_runs_cannot_share_a_directory(tmp_path: Path) -> None:
    with exclusive(tmp_path), pytest.raises(ExperimentChangedError), exclusive(tmp_path):
        pass
    with exclusive(tmp_path):
        pass


def test_a_task_whose_tests_need_the_fix_to_compile(runner: Runner, tmp_path: Path) -> None:
    (runner.clone / "tests/fixed.txt").write_text("NEEDS new")
    git("commit", "--amend", "-qam", "needs", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    change = {"gold": gold, "tests_need_the_fix_to_compile": True}
    runner, task = changed(runner, change)
    assert runner.reference(task).must_pass == ("pkg::fixed",)
    bad, wrong = changed(runner, {"fail_to_pass": ("keep",)})
    refused = pytest.raises(UnusableTaskError, match="keep already passes without the fix")
    with refused, moved(bad, tmp_path / "wrong") as there:
        there.reference(wrong)
    # A failure that does not say it was the compiler proves nothing.
    (tmp_path / "control/answer").write_text('{"outcome": "CRASH"}')
    unclear = pytest.raises(NoVerdictError, match="does not fit")
    with unclear, moved(runner, tmp_path / "other") as there:
        there.reference(task)


@pytest.mark.parametrize("lucky", ["always", "sometimes"])
@pytest.mark.parametrize(
    "agent", ["pass", "open('tests/fixed.txt', 'w').write('old')"], ids=["nothing", "only a test"]
)
def test_who_changes_no_code_solves_nothing_even_if_a_flaky_test_passes(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str, lucky: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    reference = runner.reference(task)
    (tmp_path / "control/lucky").write_text(lucky)
    monkeypatch.setenv("AGENT", agent)
    row = runner.run_trial(task, arm, 1)
    assert row.submission == reference.unfixed
    assert (row.outcome, row.quality.build_passed) == (Outcome.UNRESOLVED, lucky == "always")
    assert "not fixed: pkg::fixed; passes now but failed before" in row.detail


def test_a_crash_is_a_loss_but_breaks_no_test_it_did_not_reach(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    crash = {"outcome": "CRASH", "tests": {"pkg::fixed": "ok"}}
    (tmp_path / "control/answer").write_text(json.dumps(crash))
    monkeypatch.setenv("AGENT", "open('tests/mine.txt', 'w').write('absent')")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.quality.pass_to_pass) == (Outcome.UNRESOLVED, None)
    assert "crashed" in row.detail


def test_a_changed_test_that_the_pack_does_not_list_is_named(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, task = changed(runner, {"regression_test_files": ()})
    monkeypatch.setenv(
        "AGENT",
        "open('value.txt', 'w').write('new'); open('tests/keep.txt', 'w').write('new');"
        "open('tests/mine.txt', 'w').write('new')",
    )
    row = runner.run_trial(task, runner.pack.arms[0], 1)
    assert (row.outcome, row.changed_tests) == (Outcome.RESOLVED, ("tests/keep.txt",))


def test_a_verdict_is_kept_before_its_job_counts_as_used(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    task = runner.pack.tasks[0]
    monkeypatch.setattr(grading, "write_whole", interrupted)
    with pytest.raises(KeyboardInterrupt):
        runner.reference(task)
    assert len((runner.out / "used-jobs").read_text().splitlines()) == 1


def test_a_kept_verdict_cannot_be_counted_again_after_an_interruption(
    runner: Runner, tmp_path: Path
) -> None:
    task = runner.pack.tasks[0]
    runner.reference(task)
    # As if the runner had stopped between keeping the first verdict and marking its job.
    (runner.out / "references/one.json").unlink()
    forget_jobs(runner)
    report = runner.out / f"reports/one/{task.gold}.jsonl"
    report.write_text(report.read_text().splitlines()[0])
    (tmp_path / "control/turn").unlink()
    with pytest.raises(NoVerdictError, match="earlier job"):
        runner.reference(task)


def test_a_build_of_the_agent_never_grades_its_work(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    monkeypatch.setenv("AGENT", f"{BUILD}\n{SOLVE}\nassert build().returncode == 0")

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.grade", interrupted)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 1)
    (job,) = read_rows(runner.out)[0].quality.build_jobs
    forget_jobs(runner)
    # The service answers from a cache.
    (tmp_path / "control/answer").write_text(json.dumps({"job_id": job}))
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "earlier job" in row.detail) == (Outcome.INFRA, True), row.detail


def test_a_job_that_answers_late_is_no_new_build(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    script = runner.recipe.root / "tools/build/build.py"
    text, last = script.read_text(), "print(json.dumps(answer))\n"
    assert text.count(last) == 1
    slow = "if (control / 'slow').exists():\n    print(json.dumps(answer))\n    sys.exit(3)\n"
    script.write_text(text.replace(last, slow + last))
    runner.reference(task)
    look = """
control = os.environ["CONTROL"]
open(control + "/answer", "w").write('{"job_id": "slow-one"}')
open(control + "/slow", "w").close()
assert build().returncode == 3
os.remove(control + "/slow")
"""
    monkeypatch.setenv("AGENT", f"{BUILD}\n{SOLVE}\n{look}")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "earlier job" in row.detail) == (Outcome.INFRA, True), row.detail


def test_a_job_with_an_incomplete_report_grades_nothing_later(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    monkeypatch.setenv("AGENT", SOLVE)
    answer = tmp_path / "control/answer"
    answer.write_text(json.dumps({"job_id": "early", "tests": None}))
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "contradicts" in row.detail) == (Outcome.INFRA, True), row.detail
    answer.write_text(json.dumps({"job_id": "early"}))
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "earlier job" in row.detail) == (Outcome.INFRA, True), row.detail
    # The same for a report that only an agent could use.
    builder = runner.builder(tmp_path, "a test")
    data: JsonObject = {"job_id": "bare", "repo": "octo/repo", "commit": "c", "packages": ["pkg"]}
    bare = ToolResult("c", "test", ExitClass.PASS, Retry.NEVER, 0, "", data | {"outcome": "PASS"})

    def keep(result: ToolResult) -> None:
        grading.read_report(result, "a test")

    with pytest.raises(NoVerdictError, match="did not list the tests"):
        builder._checked(bare, "c", (("package", "pkg"),), keep)
    checked = builder._checked(bare, "c", (("package", "pkg"),), None)
    assert (checked.outcome, checked.retry) == (ExitClass.NO_VERDICT, Retry.INSPECT_FIRST)


@pytest.mark.parametrize(
    "name", ["used-jobs", "sessions", "experiment.json", "bound/redacted names"]
)
def test_a_list_that_got_lost_is_not_an_empty_one(
    runner: Runner, tmp_path: Path, name: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.run_trial(task, arm, 1)
    (runner.out / name).rename(tmp_path / "lost")
    with pytest.raises(ExperimentChangedError):
        runner.run_trial(task, arm, 2)
    (tmp_path / "lost").rename(runner.out / name)
    assert runner.run_trial(task, arm, 2).outcome is Outcome.UNRESOLVED


def test_only_the_deleted_test_itself_is_taken_away(runner: Runner, tmp_path: Path) -> None:
    clone, workspace = runner.clone, tmp_path / "w"
    git("checkout", "-q", "--detach", runner.pack.tasks[0].base, cwd=clone)
    (clone / "tests/legacy").write_text("keep")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "legacy", cwd=clone)
    base = git("rev-parse", "HEAD", cwd=clone)
    git("rm", "-q", "tests/legacy", cwd=clone)
    git("commit", "-q", "-m", "without", cwd=clone)
    gold = git("rev-parse", "HEAD", cwd=clone)
    export_base(clone, base, workspace)
    listed = ("tests/legacy", "tests/keep.txt")
    unchanged = commit_tree(clone, base, workspace, take_from=gold, take=listed)
    assert "tests/legacy" not in git("ls-tree", "-r", "--name-only", unchanged, cwd=clone)
    (workspace / "tests/legacy").unlink()
    (workspace / "tests/legacy").mkdir()
    (workspace / "tests/legacy/new_test.txt").write_text("a failing test")
    mine = commit_tree(clone, base, workspace, take_from=gold, take=listed)
    assert "tests/legacy/new_test.txt" in git("ls-tree", "-r", "--name-only", mine, cwd=clone)


def test_a_job_kept_for_one_arm_cannot_count_for_another(runner: Runner) -> None:
    task = runner.pack.tasks[0]
    runner.reference(task)
    used = (runner.out / "used-jobs").read_text().splitlines()
    # As if the runner had stopped before marking them. The next one, for any arm, catches up.
    forget_jobs(runner)
    runner.builder(runner.out, "a test")
    assert sorted((runner.out / "used-jobs").read_text().splitlines()) == sorted(used)


def test_a_failed_test_and_a_failed_build_do_not_prove_a_regression(
    runner: Runner, tmp_path: Path
) -> None:
    task = runner.pack.tasks[0]
    reference = runner.reference(task)
    builder = runner.builder(tmp_path, "a test")
    answers = [
        {"job": "x1", "failed": ["pkg::keep"], "passed": ["pkg::fixed"], "is_build_failure": False},
        {"job": "x2", "failed": [], "passed": [], "is_build_failure": True},
    ]
    mine = {"owner": builder.owner, "repo": "octo/repo"}
    subject = mine | {"commit": task.base, "package": "pkg"}
    rest = subject | {"build_passed": False, "ignored": [], "is_crash": False}
    lines = [json.dumps(answer | rest) for answer in answers]
    (tmp_path / "kept").mkdir()
    (tmp_path / f"kept/{task.base}.jsonl").write_text("\n".join(lines))
    found = grading.grade(runner.pack, task, reference, builder, task.base, tmp_path / "kept")
    assert (found.fail_to_pass, found.pass_to_pass) == (False, None)


def test_the_pack_is_one_of_the_answers(runner: Runner, tmp_path: Path) -> None:
    class Looks(Unprotected):
        def wrap(self, argv: list[str], view: View) -> list[str]:
            assert (tmp_path / "pack.yaml").resolve() in view.hidden
            raise SandboxError("seen")

    (tmp_path / "pack.yaml").write_text("gold")
    host = replace(runner.host or Host(Looks()), sandbox=Looks())
    mine = replace(runner, host=host, pack_file=tmp_path / "pack.yaml")
    with pytest.raises(SandboxError, match="seen"):
        mine.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)


def test_a_gate_runs_in_the_sandbox_and_cannot_change_the_submission(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = runner.recipe.root / "tools/probe/probe.py"
    code = "import os\nopen('value.txt', 'w').write('lost')\nassert os.path.basename(os.path.dirname(os.environ['HOME'])).startswith('gate-finish-')\n"
    first, rest = probe.read_text().split("\n", 1)
    probe.write_text(f"{first}\n{code}{rest}")
    monkeypatch.setenv("AGENT", SOLVE)
    wrapped: list[list[str]] = []
    places: list[Path] = []

    class Notes(Unprotected):
        def wrap(self, argv: list[str], view: View) -> list[str]:
            wrapped.append(argv)
            places.append(view.workspace)
            return argv

    host = replace(runner.host or Host(Notes()), sandbox=Notes())
    row = replace(runner, host=host).run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail
    assert [argv[0] for argv in wrapped] == ["env", "claude", "claude", "env"]
    # The merged fix and the submission are looked at in paths of the same length.
    on_the_fix, *_, on_the_work = places
    assert [len(p) for p in on_the_fix.parts] == [len(p) for p in on_the_work.parts]


def test_time_lost_to_a_build_without_a_verdict_is_no_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = "open(os.environ['CONTROL'] + '/down', 'w').close()"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{down}\nbuild()\nimport time; time.sleep(120)")
    protocol = runner.pack.protocol.model_copy(update={"wall_limit_s": 5})
    pack = runner.pack.model_copy(update={"protocol": protocol})
    row = replace(runner, pack=pack).run_trial(pack.tasks[0], pack.arms[0], 1)
    assert row.outcome is Outcome.INVALID, row.detail
    assert "gave no verdict" in row.detail


def test_a_secret_in_a_model_name_is_not_stored(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MODEL_LOGIN", "runner-secret")
    monkeypatch.setenv("REPORT", json.dumps({"modelUsage": {"x-runner-secret": {}}}))
    host = replace(runner.host or Host(Unprotected()), pass_secrets=("MODEL_LOGIN", PLAN_TOKEN))
    row = replace(runner, host=host).run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.INVALID
    assert "runner-secret" not in row.model_dump_json()


def test_a_pack_inside_the_recipe_is_refused(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    pack_file = runner.recipe.root / "tools/build/pack.yaml"
    pack_file.write_text("gold")
    with pytest.raises(SandboxError, match="could get a copy"):
        replace(runner, pack_file=pack_file).run_trial(task, arm, 1)


def test_a_checkout_of_the_fix_inside_the_recipe_is_refused(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    copy = runner.recipe.root / "tools/probe/fixture"
    git("worktree", "add", "-q", "--detach", str(copy), task.gold, cwd=runner.clone)
    with pytest.raises(SandboxError, match="could get a copy"):
        runner.run_trial(task, arm, 1)


def test_a_recipe_inside_a_checkout_of_the_fix_is_refused(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    release = runner.clone.parent / "release"
    git("worktree", "add", "-q", "--detach", str(release), task.gold, cwd=runner.clone)
    shutil.copytree(runner.recipe.root, release / "recipe")
    with pytest.raises(SandboxError, match="could get a copy"):
        replace(runner, recipe=load_recipe(release / "recipe")).run_trial(task, arm, 1)


def test_a_hook_in_a_submission_never_runs(runner: Runner, tmp_path: Path) -> None:
    task = runner.pack.tasks[0]
    ran, work = tmp_path / "ran", tmp_path / "work"
    (work / "hooks").mkdir(parents=True)
    (work / "hooks/post-checkout").write_text(f"#!/bin/sh\ntouch {ran}\n")
    (work / "hooks/post-checkout").chmod(0o755)
    commit = commit_tree(runner.clone, task.base, work)
    git("config", "core.hooksPath", "hooks", cwd=runner.clone)
    git("worktree", "add", "-q", "--detach", str(tmp_path / "checkout"), commit, cwd=runner.clone)
    git("checkout", "-q", "--force", "--detach", commit, cwd=tmp_path / "checkout")
    assert (tmp_path / "checkout/hooks/post-checkout").exists()
    assert not ran.exists()
    # The build tool's own git would still run it.
    with pytest.raises(GitError, match="use a fresh clone"):
        runner.reference(task)


def test_a_stricter_version_of_a_test_is_no_proof_of_a_regression(runner: Runner) -> None:
    (runner.clone / "tests/fixed.txt").unlink()
    (runner.clone / "tests/keep.txt").write_text("new")
    git("commit", "--amend", "-qam", "stricter", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    change = {"gold": gold, "hidden_test_files": ("tests/keep.txt",), "fail_to_pass": ("keep",)}
    runner, task = changed(runner, change)
    with pytest.raises(UnusableTaskError, match="no test passes before and after"):
        runner.reference(task)


def test_a_build_tool_that_could_load_the_agents_code_is_refused(runner: Runner) -> None:
    manifest = runner.recipe.root / "tools/build/tool.yaml"
    module = CONTRACT | {"command": "python3", "args": ["-m", "build_client"]}
    manifest.write_text(yaml.safe_dump(module))
    with pytest.raises(SandboxError, match="must be a file in the recipe"):
        replace(runner, recipe=load_recipe(runner.recipe.root)).claim()


def test_a_base_that_is_not_the_parent_is_refused(runner: Runner) -> None:
    git("commit", "-q", "--allow-empty", "-m", "later", cwd=runner.clone)
    later = git("rev-parse", "HEAD", cwd=runner.clone)
    runner, task = changed(runner, {"gold": later})
    with pytest.raises(UnusableTaskError, match="but the parent of"):
        runner.reference(task)


def test_a_test_that_the_fix_renames_must_still_pass(runner: Runner) -> None:
    git("mv", "tests/keep.txt", "tests/renamed.txt", cwd=runner.clone)
    (runner.clone / "tests/other.txt").write_text("keep")
    git("add", "-A", cwd=runner.clone)
    git("commit", "--amend", "-q", "-m", "renamed", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    files = ("tests/keep.txt", "tests/renamed.txt")
    runner, task = changed(runner, {"gold": gold, "regression_test_files": files})
    assert runner.reference(task).must_still_pass == ("pkg::renamed",)


def test_one_gate_cannot_help_or_harm_the_next(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    look = (
        "clean = not os.path.exists('made') and os.path.exists('value.txt')\n"
        "open('made', 'w').close(); os.remove('value.txt')\n"
        "verdict = {'schema': 'apss.hook-verdict/v1', 'decision': 'allow' if clean else 'deny'}\n"
        "print(json.dumps(verdict))"
    )
    root = write_recipe(tmp_path / "two", [STOP, STOP | {"id": "again"}], look)
    shutil.copytree(runner.recipe.root / "tools/build", root / "tools/build")
    monkeypatch.setenv("AGENT", SOLVE)
    mine = replace(runner, recipe=load_recipe(root))
    row = mine.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail


def test_a_test_that_disappears_is_missed_even_if_the_pack_does_not_name_it(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (runner.clone / "tests/also.txt").write_text("new")
    git("add", "-A", cwd=runner.clone)
    git("commit", "--amend", "-q", "-m", "also", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    files = ("tests/fixed.txt", "tests/also.txt")
    runner, task = changed(runner, {"gold": gold, "hidden_test_files": files})
    assert runner.reference(task).must_pass == ("pkg::fixed", "pkg::also")
    left = {"outcome": "PASS", "tests": {"pkg::fixed": "ok", "pkg::keep": "ok"}}
    (tmp_path / "control/answer").write_text(json.dumps(left))
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(task, runner.pack.arms[0], 1)
    assert (row.outcome, row.detail) == (Outcome.UNRESOLVED, "not fixed: pkg::also")


def test_only_what_the_pack_holds_can_run(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    _, other = changed(runner, {"prompt": "Write new keep into value.txt. " * 3})
    faster = arm.model_copy(update={"model": "claude-haiku-5-5"})
    for what in ((other, arm, 1), (task, faster, 1), (task, arm, 0), (task, arm, 3)):
        with pytest.raises(ExperimentChangedError, match="is not from this"):
            runner.run_trial(*what)
    with pytest.raises(ExperimentChangedError, match="is not from this"):
        runner.reference(other)


def test_a_declared_model_is_stored_as_it_is(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAX_THINKING_TOKENS", "opus")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.effective.observed_models == ("claude-opus-5-6",)
    assert row.effective.output_seen


def test_a_report_that_says_two_things_is_no_report(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = Path(os.environ["PATH"].split(os.pathsep)[0]) / "claude"
    twice = 'print(\'{"subtype": "error", \' + json.dumps(report)[1:])'
    text = script.read_text()
    script.write_text(re.sub(r"^print\(json.dumps\(report.*$", lambda _: twice, text, flags=re.M))
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert (row.outcome, row.detail) == (Outcome.INVALID, "claude ended with no report")


@pytest.mark.parametrize("part", ["objects", "objects/pack"])
def test_a_clone_with_its_history_elsewhere_is_refused(
    runner: Runner, tmp_path: Path, part: str
) -> None:
    inside = runner.clone / ".git" / part
    inside.rename(tmp_path / "elsewhere")
    inside.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(GitError, match="is a link"):
        check_clone(runner.clone)


def test_a_pack_with_a_second_name_is_refused(runner: Runner, tmp_path: Path) -> None:
    (tmp_path / "pack.yaml").write_text("gold")
    mine = replace(runner, pack_file=tmp_path / "pack.yaml")
    assert mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1).outcome is Outcome.UNRESOLVED
    (tmp_path / "notes.yaml").hardlink_to(tmp_path / "pack.yaml")
    with pytest.raises(SandboxError, match="second name"):
        mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 2)


def test_an_interrupted_exit_gate_costs_no_second_session(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    count = "open(os.environ['CONTROL'] + '/sessions', 'a').write('x')"
    monkeypatch.setenv("AGENT", f"{SOLVE}; {count}")

    runner.prepare(task)

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.run_exit_gate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 1)
    (waiting,) = read_rows(runner.out)
    assert (waiting.outcome, waiting.gates_pending) == (Outcome.INFRA, True)
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.gates_pending) == (Outcome.RESOLVED, False), row.detail
    assert (row.submission, row.started_at) == (waiting.submission, waiting.started_at)
    assert (tmp_path / "control/sessions").read_text() == "x"


@pytest.mark.parametrize("left", ["locked", "half made", "being made"])
def test_an_interrupted_checkout_does_not_stop_the_grading(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    count = "open(os.environ['CONTROL'] + '/sessions', 'a').write('x')"
    monkeypatch.setenv("AGENT", f"{SOLVE}; {count}")
    real = grading.read_report

    def then_the_worker_is_lost(result: ToolResult, of: str) -> grading.Report:
        (tmp_path / "control/down").touch()
        return real(result, of)

    with monkeypatch.context() as patch:
        patch.setattr(grading, "read_report", then_the_worker_is_lost)
        waiting = runner.run_trial(task, arm, 1)
    assert (waiting.outcome, len(waiting.quality.grading_jobs)) == (Outcome.INFRA, 1)
    (tmp_path / "control/down").unlink()
    # As if the runner had been killed in its next checkout.
    (trial,) = runner.out.glob("trials/*")
    checkout = trial / "checkout"
    git("worktree", "add", "-q", "--detach", str(checkout), cwd=runner.clone)
    about = Path(git("rev-parse", "--absolute-git-dir", cwd=checkout))
    if left == "locked":
        (about / "index.lock").touch()
    else:
        (checkout / ".git").unlink()
    if left == "being made":
        (about / "locked").write_text("initializing")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.submission) == (Outcome.RESOLVED, waiting.submission), row.detail
    # The verdict from before counts, and nobody paid again.
    assert row.quality.grading_jobs[:1] == waiting.quality.grading_jobs
    assert len(row.quality.grading_jobs) == 2
    assert (tmp_path / "control/sessions").read_text() == "x"


@pytest.mark.parametrize(
    "name", ["sessions", "used-jobs", ".sessions.draft", "bound/redacted names", "clone/notes"]
)
def test_files_of_somebody_else_in_the_output_directory_are_never_touched(
    runner: Runner, name: str
) -> None:
    theirs = runner.out / name
    theirs.parent.mkdir(exist_ok=True)
    theirs.write_text("work of a week\n")
    with pytest.raises(ExperimentChangedError, match="Use a new directory"):
        runner.reference(runner.pack.tasks[0])
    assert theirs.read_text() == "work of a week\n"
    assert {p for p in runner.out.rglob("*") if p.is_file()} == {theirs, runner.out / "lock"}


def test_a_beginning_that_was_interrupted_is_not_written_over(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = write_whole

    def stop_at_the_last(path: Path, text: str) -> None:
        if path.name == "experiment.json":
            raise KeyboardInterrupt
        real(path, text)

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.write_whole", stop_at_the_last)
        with pytest.raises(KeyboardInterrupt):
            runner.claim()
    # One file with an id may as well be somebody else's. Nothing is lost by starting elsewhere.
    before = (runner.out / "sessions").read_text()
    with pytest.raises(ExperimentChangedError, match="Use a new directory"):
        runner.claim()
    assert (runner.out / "sessions").read_text() == before


def test_a_trial_leaves_no_checkout_and_has_its_own_umask(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = git("worktree", "list", "--porcelain", cwd=runner.clone)
    monkeypatch.setenv("AGENT", f"{SOLVE}\nassert os.umask(0) == 0o022")
    old = os.umask(0o077)
    try:
        row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    finally:
        os.umask(old)
    assert row.outcome is Outcome.RESOLVED, row.detail
    assert git("worktree", "list", "--porcelain", cwd=runner.clone) == before
    assert not list(runner.out.rglob("checkout-*"))
    # So nobody else can read what the caller wanted to keep private.
    assert runner.out.stat().st_mode & 0o777 == 0o700


def test_what_a_gate_leaves_behind_does_not_stop_the_next_try(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = """
import pathlib
if "extra" not in pathlib.Path("value.txt").read_text():
    print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "allow"}))
    sys.exit(0)
cache = pathlib.Path.home() / "cache"
cache.mkdir()
(cache / "entry").write_text("cached")
cache.chmod(0o500)
sys.exit(3)
"""
    root = write_recipe(tmp_path / "strict", [STOP], f"import sys\n{body}")
    shutil.copytree(runner.recipe.root / "tools/build", root / "tools/build")
    # The gate has nothing against the merged fix, which does not say "extra".
    monkeypatch.setenv("AGENT", SOLVE.replace("new keep", "new keep extra"))
    mine = replace(runner, recipe=load_recipe(root))
    row = mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    left = list(mine.out.glob("trials/*/gate-*/home/cache"))
    for cache in left:
        cache.chmod(0o700)
    assert (row.outcome, len(left)) == (Outcome.UNRESOLVED, 3), row.detail
    assert row.rules_broken == ("exit gate finish gave no verdict in 3 tries",)


def test_a_gate_that_refuses_the_fix_itself_makes_the_task_unusable(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As one that guards generated files would, if the hidden tests are generated.
    body = """
import subprocess
said = subprocess.run(["git", "status", "--porcelain", "-uall"], capture_output=True, text=True)
refuses = "tests/fixed.txt" in said.stdout
print(json.dumps({"schema": "apss.hook-verdict/v1", "decision": "deny" if refuses else "allow"}))
"""
    root = write_recipe(tmp_path / "strict", [STOP], body)
    shutil.copytree(runner.recipe.root / "tools/build", root / "tools/build")
    count = "open(os.environ['CONTROL'] + '/sessions', 'a').write('x')"
    monkeypatch.setenv("AGENT", f"{SOLVE}; {count}")
    mine = replace(runner, recipe=load_recipe(root))
    with pytest.raises(UnusableTaskError, match="exit gate finish does not let the merged fix"):
        mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    assert not (tmp_path / "control/sessions").exists()
    assert not list(mine.out.glob("trials/*"))


def test_another_version_of_this_package_is_another_experiment(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours = tmp_path / "syn_recipe"
    shutil.copytree(Path(grading.__file__).parents[1], ours)
    monkeypatch.setattr("syn_recipe.evals.runner._OURS", ours)
    # Also between `check` and `run`.
    runner.reference(runner.pack.tasks[0])
    (ours / "__pycache__").mkdir(exist_ok=True)
    (ours / "__pycache__/more.pyc").write_text("made by a run")
    runner.claim()
    (ours / "runtime/build_client.py").write_text("raise SystemExit(3)")
    with pytest.raises(ExperimentChangedError, match="another version of this package"):
        runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)


def test_the_build_tool_gets_only_what_is_named_and_the_same_each_time(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    for name in ("PROFILE", "BUILD_PAT", "FORGOTTEN"):
        monkeypatch.setenv(name, "first")
    host = replace(
        runner.host or Host(Unprotected()),
        build_env=("CONTROL", "PROFILE"),
        build_secrets=("BUILD_PAT",),
    )
    mine = replace(runner, host=host)
    given = host.tool_env()
    assert (given["PROFILE"], given["BUILD_PAT"], "FORGOTTEN" in given) == ("first", "first", False)
    mine.run_trial(task, arm, 1)
    # A credential can be renewed, and nobody uses the other one.
    monkeypatch.setenv("BUILD_PAT", "second")
    monkeypatch.setenv("FORGOTTEN", "second")
    mine.run_trial(task, arm, 2)
    monkeypatch.setenv("PROFILE", "second")
    with pytest.raises(ExperimentChangedError, match="another build environment"):
        mine.claim()
    monkeypatch.setenv("PROFILE", "first")
    mine.claim()
    # Without it, the service may build somewhere else.
    monkeypatch.delenv("BUILD_PAT")
    with pytest.raises(ExperimentChangedError, match="another build environment"):
        mine.claim()


@pytest.mark.parametrize("ending", ["", "import time; time.sleep(120)"])
def test_a_refused_request_is_nobodys_loss_however_the_session_ends(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, ending: str
) -> None:
    refuses = "open(os.environ['CONTROL'] + '/refuses', 'w').close()"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{refuses}\nassert build().returncode\n{ending}")
    protocol = runner.pack.protocol.model_copy(update={"wall_limit_s": 8})
    pack = runner.pack.model_copy(update={"protocol": protocol})
    row = replace(runner, pack=pack).run_trial(pack.tasks[0], pack.arms[0], 1)
    assert (row.outcome, "did not accept" in row.detail) == (Outcome.INVALID, True), row.detail


def test_a_credential_in_the_name_of_a_changed_test_is_not_stored(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner, task = changed(runner, {"regression_test_files": ()})
    monkeypatch.setenv("BUILD_PAT", "keep")
    host = replace(runner.host or Host(Unprotected()), redact=("BUILD_PAT",))
    monkeypatch.setenv("AGENT", f"{SOLVE}; open('tests/keep.txt', 'w').write('new')")
    row = replace(runner, host=host).run_trial(task, runner.pack.arms[0], 1)
    assert row.changed_tests == ("tests/[removed].txt",)


def test_the_same_recipe_in_another_place_is_another_experiment(
    runner: Runner, tmp_path: Path
) -> None:
    runner.claim()
    shutil.copytree(runner.recipe.root, tmp_path / "release/recipe")
    moved = replace(runner, recipe=replace(runner.recipe, root=tmp_path / "release/recipe"))
    with pytest.raises(ExperimentChangedError, match="another directory of the recipe"):
        moved.claim()
    (tmp_path / "way").symlink_to(runner.recipe.root)
    replace(runner, recipe=replace(runner.recipe, root=tmp_path / "way")).claim()


def test_attributes_for_a_test_the_agent_never_saw_do_not_block_grading(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    rule = "tests/fixed.txt working-tree-encoding=NOT-A-REAL-ENCODING"
    monkeypatch.setenv("AGENT", f"{SOLVE}; open('.gitattributes', 'w').write('{rule}')")
    row = runner.run_trial(task, arm, 1)
    assert not row.gates_pending
    assert runner.is_done(task, arm, 1), row.detail


def test_files_that_the_grader_cannot_copy_are_the_agents_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    runner.prepare(task)

    def fails(*_: object) -> None:
        raise GitError("no copy")

    monkeypatch.setattr("syn_recipe.evals.runner.export_submission", fails)
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "no copy" in row.detail) == (Outcome.UNRESOLVED, True)


@pytest.mark.parametrize("depth", [18, 1500])
def test_what_the_agent_leaves_in_its_repository_does_not_cost_the_session(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, depth: int
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    name = "d" * (250 if depth < 100 else 1)
    deep = f"for _ in range({depth}): os.mkdir('{name}'); os.chdir('{name}')"
    monkeypatch.setenv("AGENT", f"{SOLVE}\nos.chdir('.git')\n{deep}")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.submission is not None) == (Outcome.RESOLVED, True), row.detail
    assert runner.is_done(task, arm, 1)


def test_what_the_clone_has_checked_out_does_not_change_an_export(
    runner: Runner, tmp_path: Path
) -> None:
    clone, base = runner.clone, runner.pack.tasks[0].base
    (clone / "lines").write_text("one\ntwo\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "lines", cwd=clone)
    lines = git("rev-parse", "HEAD", cwd=clone)
    export_base(clone, lines, tmp_path / "before")
    (clone / ".gitattributes").write_text("lines text eol=crlf\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "attributes", cwd=clone)
    export_base(clone, lines, tmp_path / "after")
    export_submission(clone, base, lines, tmp_path / "graded")
    # A commit's own rules do count.
    export_base(clone, git("rev-parse", "HEAD", cwd=clone), tmp_path / "own")
    found = [(tmp_path / n / "lines").read_bytes() for n in ("before", "after", "graded", "own")]
    assert found == [b"one\ntwo\n"] * 3 + [b"one\r\ntwo\r\n"]
    trees = [git("rev-parse", "HEAD^{tree}", cwd=tmp_path / name) for name in ("before", "after")]
    assert trees[0] == trees[1]


@pytest.mark.parametrize("is_long", [True, False])
def test_the_name_of_a_refused_file_gives_no_secret_away(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, is_long: bool
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("BUILD_PAT", "demo-value")
    host = replace(runner.host or Host(Unprotected()), redact=("BUILD_PAT",))
    # Not in one piece in here, because a report of the fake agent may quote its own code.
    bad = "os.symlink('value.txt', 'demo' + '-value')"
    if is_long:
        bad = (
            "here = os.getcwd()\nfor part in ['a' * 51 + 'demo' + '-value', *['b' * 200] * 10]:\n"
            "    os.mkdir(part); os.chdir(part)\nopen('new', 'w').close(); os.chdir(here)"
        )
    check = (
        "said = build()\nassert said.returncode\nassert 'demo-v' not in said.stdout + said.stderr"
    )
    monkeypatch.setenv("AGENT", f"{BUILD}\n{SOLVE}\n{bad}\n{check}")
    row = replace(runner, host=host).run_trial(task, arm, 1)
    assert (row.outcome, "demo-v" in row.detail) == (Outcome.UNRESOLVED, False), row.detail


@pytest.mark.parametrize(
    "secret", ['demo"value', "demo\\value", "demo\nvalue", "demo-välue", "demo\x01v"]
)
def test_a_secret_is_also_found_the_way_git_and_json_spell_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret: str
) -> None:
    monkeypatch.setenv("BUILD_PAT", secret)
    git("init", "-q", cwd=tmp_path)
    (tmp_path / secret).touch()
    git("add", "-A", cwd=tmp_path)
    by_git = git("ls-files", cwd=tmp_path)
    by_git_too = git("-c", "core.quotePath=false", "ls-files", cwd=tmp_path)
    for text in (secret, by_git, by_git_too, json.dumps(secret)):
        assert clean(text, ("BUILD_PAT",)).strip('"') == "[removed]", text


def test_a_link_named_like_a_secret_gives_nothing_away(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUILD_PAT", 'demo"value')
    host = replace(runner.host or Host(Unprotected()), redact=("BUILD_PAT",))
    link = "os.symlink('value.txt', 'demo' + chr(34) + 'value')"
    check = "said = build()\nassert said.returncode\nassert 'demo' not in said.stdout + said.stderr"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{SOLVE}\n{link}\n{check}")
    row = replace(runner, host=host).run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.UNRESOLVED, row.detail
    assert row.detail.startswith("[removed] is a new or changed symlink")


def test_a_task_that_git_solves_by_itself_is_refused(runner: Runner) -> None:
    clone = runner.clone
    git("checkout", "-q", "--detach", runner.pack.tasks[0].base, cwd=clone)
    (clone / "lines").write_bytes(b"x\r\n")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "lines", cwd=clone)
    (clone / ".gitattributes").write_text("lines text eol=lf\n")
    git("add", ".gitattributes", cwd=clone)
    git("commit", "-q", "-m", "a rule that is not applied", cwd=clone)
    base = git("rev-parse", "HEAD", cwd=clone)
    (clone / "value.txt").write_text("new keep")
    (clone / "tests/fixed.txt").write_text("new")
    git("add", "--renormalize", ".", cwd=clone)
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "gold", cwd=clone)
    gold = git("rev-parse", "HEAD", cwd=clone)
    runner, task = changed(runner, {"base": base, "gold": gold})
    with pytest.raises(UnusableTaskError, match="git itself changes lines when nobody"):
        runner.reference(task)


def test_a_submission_without_any_file_can_be_looked_at(runner: Runner, tmp_path: Path) -> None:
    clone, base = runner.clone, runner.pack.tasks[0].base
    empty = git("hash-object", "-t", "tree", "-w", "/dev/null", cwd=clone)
    nothing = git("commit-tree", empty, "-p", base, "-m", "nothing", cwd=clone)
    export_submission(clone, base, nothing, tmp_path / "w")
    left = git("status", "--porcelain", cwd=tmp_path / "w").splitlines()
    assert left
    assert all(line.startswith(" D ") for line in left)


def test_a_python_that_cannot_start_a_script_is_refused(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("syn_recipe.evals.runner.python", lambda: "/srv/Python Tools/bin/python3")
    with pytest.raises(SandboxError, match="has a space"):
        runner.prepare(runner.pack.tasks[0])


def test_a_python_whose_links_change_is_another_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "python"
    for name in ("bin", "v1", "v2", "lib/__pycache__"):
        (prefix / name).mkdir(parents=True)
    (prefix / "bin/python").write_text("python")
    (prefix / "current").symlink_to("v1")
    monkeypatch.setattr("syn_recipe.evals.sandbox.python", lambda: str(prefix / "bin/python"))
    before = Bubblewrap().describe()
    (prefix / "lib/__pycache__/cached.pyc").write_text("made by a run")
    assert Bubblewrap().describe() == before
    (prefix / "current").unlink()
    (prefix / "current").symlink_to("v2")
    assert Bubblewrap().describe() != before


def test_gates_that_ran_after_an_interruption_still_count(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    verdict = "{'schema': 'apss.hook-verdict/v1', 'decision': how}"
    how = "how = 'deny' if 'extra' in open('value.txt').read() else 'allow'"
    root = write_recipe(tmp_path / "strict", [STOP], f"{how}\nprint(json.dumps({verdict}))")
    shutil.copytree(runner.recipe.root / "tools/build", root / "tools/build")
    # The gate has nothing against the merged fix, which does not say "extra".
    monkeypatch.setenv("AGENT", SOLVE.replace("new keep", "new keep extra"))
    mine = replace(runner, recipe=load_recipe(root))
    row = mine.run_trial(mine.pack.tasks[0], mine.pack.arms[0], 1)
    assert (row.outcome, row.rules_broken) == (Outcome.UNRESOLVED, ("exit gate finish refused",))
    assert (row.quality.invariant_violations, row.gates_pending) == (1, False)


@pytest.mark.parametrize(
    ("outcome", "tests", "counts"),
    [
        ("TEST_FAIL", {"pkg::fixed": "ok", "pkg::keep": "failed"}, {"passed": 2, "total": 2}),
        ("BUILD_FAIL", {}, {"passed": 2, "failed": 1, "total": 3}),
        ("BUILD_FAIL", {}, ["pkg::fixed"]),
        ("BUILD_FAIL", {"pkg::keep": "ok"}, {"failed": 0}),
        ("TEST_FAIL", {"pkg::keep": "ok"}, {"failed": 0}),
        ("TEST_FAIL", {}, {"failed": 1}),
        ("TEST_FAIL", {"pkg::fixed": "ok", "pkg::keep": "failed"}, ["pkg::fixed"]),
    ],
)
def test_a_failure_that_contradicts_its_counts_is_no_verdict(
    runner: Runner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    tests: dict[str, str],
    counts: dict[str, int] | list[str],
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    kind = "failed" if isinstance(counts, list) else "counts"
    said = {"outcome": outcome, "tests": tests, kind: counts}
    (tmp_path / "control/answer").write_text(json.dumps(said))
    # The agent is told the same: no verdict.
    lost = "open('value.txt', 'w').write('lost'); assert build().returncode == 3"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{lost}\nopen('value.txt', 'w').write('old keep')")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "contradicts" in row.detail) == (Outcome.INFRA, True), row.detail


@pytest.mark.parametrize("part", ["references", "reports", "trials"])
def test_results_behind_a_link_are_refused(runner: Runner, tmp_path: Path, part: str) -> None:
    (tmp_path / "agent-home").mkdir()
    runner.out.mkdir(parents=True, exist_ok=True)
    (runner.out / part).symlink_to(tmp_path / "agent-home")
    with pytest.raises(SandboxError, match="is a link"):
        runner.reference(runner.pack.tasks[0])
    assert not list((tmp_path / "agent-home").iterdir())


@pytest.mark.parametrize("hard", [False, True])
def test_a_lock_that_is_a_link_destroys_nothing(tmp_path: Path, hard: bool) -> None:
    out, row = tmp_path / "out", tmp_path / "out/trials/a/row.json"
    row.parent.mkdir(parents=True)
    out.chmod(0o700)
    row.write_text("a result")
    if hard:
        (out / "lock").hardlink_to(row)
    else:
        (out / "lock").symlink_to(row)
    with pytest.raises(ExperimentChangedError, match="lock"), exclusive(out):
        pass
    assert row.read_text() == "a result"


def test_a_link_the_agent_made_does_not_stop_the_experiment(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", "os.symlink('value.txt', os.environ['HOME'] + '/mine')")
    runner.run_trial(task, arm, 1)
    assert runner.run_trial(task, arm, 2).outcome is Outcome.UNRESOLVED


def test_a_gate_that_refused_is_not_asked_again(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = write_recipe(tmp_path / "two", [STOP, STOP | {"id": "again"}], ALLOW)
    shutil.copytree(runner.recipe.root / "tools/build", root / "tools/build")
    mine = replace(runner, recipe=load_recipe(root))
    (task,), (arm,) = mine.pack.tasks, mine.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    mine.prepare(task)
    asked: list[str] = []

    def answers(_recipe: object, hook: Hook, *_: object) -> GateResult:
        asked.append(hook.id)
        if asked == ["finish", "again"]:
            raise KeyboardInterrupt
        return GateResult(hook.id, passed=len(asked) > 1, detail="")

    monkeypatch.setattr("syn_recipe.evals.runner.run_exit_gate", answers)
    with pytest.raises(KeyboardInterrupt):
        mine.run_trial(task, arm, 1)
    row = mine.run_trial(task, arm, 1)
    assert asked == ["finish", "again", "again"]
    assert (row.outcome, row.rules_broken) == (Outcome.UNRESOLVED, ("exit gate finish refused",))


@pytest.mark.parametrize(
    "fault", ["the same job twice", "another commit", "another repo", "another trial"]
)
def test_a_stored_verdict_has_to_be_about_this_and_a_job_of_its_own(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    runner.reference(task)

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.grade", interrupted)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 1)
    (waiting,) = read_rows(runner.out)
    (trial,) = (runner.out / "trials").iterdir()
    experiment = json.loads((runner.out / "experiment.json").read_text())["id"]
    whose = "0123" if fault == "another trial" else trial.name
    report = grading.Report(
        owner=f"{experiment} trial {whose}",
        job="j1",
        repo="fork/repo" if fault == "another repo" else "octo/repo",
        commit=task.gold if fault == "another commit" else str(waiting.submission),
        package="pkg",
        build_passed=True,
        passed=frozenset({"pkg::fixed", "pkg::keep"}),
        failed=frozenset(),
        ignored=frozenset(),
        is_build_failure=False,
        is_crash=False,
    )
    lines = [
        report,
        report if fault == "the same job twice" else report.model_copy(update={"job": "j2"}),
    ]
    (trial / "reports").mkdir(exist_ok=True)
    stored = trial / f"reports/{waiting.submission}.jsonl"
    stored.write_text("\n".join(line.model_dump_json() for line in lines))
    with pytest.raises(grading.KeptReportError):
        runner.run_trial(task, arm, 1)


@pytest.mark.parametrize(
    "swap",
    [
        {"task": "other"},
        {"gold": "f" * 40},
        {"must_still_pass": ["pkg::fixed"]},
        {"must_pass": []},
        {"owner": "another"},
    ],
)
def test_a_stored_reference_has_to_be_about_this_task(
    runner: Runner, swap: dict[str, str | list[str]]
) -> None:
    task = runner.pack.tasks[0]
    runner.reference(task)
    path = runner.out / "references/one.json"
    path.write_text(json.dumps(json.loads(path.read_text()) | swap))
    with pytest.raises(grading.KeptReportError, match="is not about one"):
        runner.reference(task)


def test_an_operation_the_tool_does_not_have_stops_before_any_session(runner: Runner) -> None:
    pack = runner.pack.model_copy(update={"agent_operations": ("tset",)})
    wrong = replace(runner, pack=pack)
    with pytest.raises(UnusableTaskError, match="cannot do what the pack asks for"):
        wrong.run_trial(pack.tasks[0], pack.arms[0], 1)
    assert not (runner.out / "trials").exists()


def test_an_interruption_gives_a_gate_no_extra_try(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    runner.prepare(task)
    asked: list[str] = []

    def answers(_recipe: object, hook: Hook, *_: object) -> GateResult:
        asked.append(hook.id)
        if len(asked) == 3:
            raise KeyboardInterrupt
        return GateResult(hook.id, passed=len(asked) > 4, detail="", has_verdict=len(asked) > 4)

    monkeypatch.setattr("syn_recipe.evals.runner.run_exit_gate", answers)
    with pytest.raises(KeyboardInterrupt):
        runner.run_trial(task, arm, 1)
    row = runner.run_trial(task, arm, 1)
    # The third was never finished, so it is repeated. A fifth would have passed.
    assert (len(asked), row.outcome) == (4, Outcome.UNRESOLVED)
    assert row.rules_broken == ("exit gate finish gave no verdict in 3 tries",)


def test_a_commit_that_the_tool_does_not_accept_is_not_the_agents_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)

    def refuses(*_: object, **__: object) -> None:
        msg = "sha does not accept this"
        raise InvalidCallError(msg)

    monkeypatch.setattr("syn_recipe.evals.broker.call", refuses)
    monkeypatch.setenv("AGENT", f"{BUILD}\nassert build().returncode")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "did not accept a commit" in row.detail) == (Outcome.INVALID, True)


def test_a_submission_must_be_buildable_too(runner: Runner) -> None:
    task = runner.pack.tasks[0]
    path = runner.recipe.root / "tools/build/tool.yaml"
    contract = json.loads(json.dumps(CONTRACT))
    only_base = {"type": "string", "enum": [task.base]}
    contract["contract"]["operations"][0]["input"]["properties"]["sha"] = only_base
    path.write_text(yaml.safe_dump(contract))
    with pytest.raises(UnusableTaskError, match="sha does not accept"):
        replace(runner, recipe=load_recipe(runner.recipe.root)).reference(task)


def test_a_capped_session_without_a_list_price_is_no_result(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    monkeypatch.setenv(
        "REPORT", json.dumps({"modelUsage": {"claude-opus-5-6": {"outputTokens": 2}}})
    )
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert (row.outcome, "no list price" in row.detail) == (Outcome.INVALID, True)


@pytest.mark.parametrize("silent", [2, 3])
def test_a_gate_without_a_verdict_is_asked_again(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, silent: int
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    runner.prepare(runner.pack.tasks[0])
    asked: list[str] = []

    def answers(_recipe: object, hook: Hook, *_: object) -> GateResult:
        asked.append(hook.id)
        spoke = len(asked) > silent
        return GateResult(hook.id, passed=spoke, detail="", has_verdict=spoke)

    monkeypatch.setattr("syn_recipe.evals.runner.run_exit_gate", answers)
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert len(asked) == 3
    lost = ("exit gate finish gave no verdict in 3 tries",)
    expected = (Outcome.RESOLVED, ()) if silent == 2 else (Outcome.UNRESOLVED, lost)
    assert (row.outcome, row.rules_broken) == expected


@pytest.mark.parametrize(
    "swap",
    [
        {"is_crash": True},
        {"is_build_failure": True},
        {"failed": ["pkg::other"]},
        {"build_passed": False},
        {"ignored": ["pkg::keep"]},
        {"build_passed": False, "is_build_failure": True},
    ],
)
def test_a_stored_report_has_to_be_possible(
    tmp_path: Path, swap: dict[str, bool | list[str]]
) -> None:
    good = {
        "owner": "x",
        **{"job": "j", "repo": "o/r", "commit": "c", "package": "pkg", "build_passed": True},
        **{"passed": ["pkg::keep"], "failed": [], "ignored": []},
        **{"is_build_failure": False, "is_crash": False},
    }
    path = tmp_path / "c.jsonl"
    path.write_text(json.dumps(good))
    assert grading.kept_jobs(tmp_path, "x") == ("j",)
    path.write_text(json.dumps(good | swap))
    with pytest.raises(grading.KeptReportError, match="something else than verdicts"):
        grading.kept_jobs(tmp_path, "x")


def test_a_session_that_cost_too_much_is_a_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    monkeypatch.setenv("REPORT", json.dumps({"total_cost_usd": 2.5}))
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, row.detail, row.usage.cost_usd) == (Outcome.LIMIT, "cost limit", 2.5)


def test_an_agent_is_not_told_of_a_failure_that_nobody_counted(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    script = runner.recipe.root / "tools/build/build.py"
    assert 'if operation == "test-report"' in script.read_text()
    look = "open('value.txt', 'w').write('lost')\n"
    for n, said in enumerate(
        (
            {"counts": {"failed": 0}},
            {"failed": ["keep"], "counts": {"passed": 1, "failed": 0, "total": 1}},
            {"failed": ["a", "b"], "counts": {"failed": 1}},
            {"counts": {"passed": 1, "total": 1}},
        )
    ):
        (tmp_path / f"control/said{n}").write_text(json.dumps(said))
        copy = f"open(c + '/answer', 'w').write(open(c + '/said{n}').read())"
        look += f"c = os.environ['CONTROL']; {copy}\nassert build().returncode == 3, {n}\n"
    look += "os.remove(c + '/answer'); open('value.txt', 'w').write('old keep')"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{look}")
    row = runner.run_trial(task, arm, 1)
    assert row.outcome is Outcome.UNRESOLVED, row.detail


def test_a_hidden_credential_stays_hidden(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    host = runner.host or Host(Unprotected())
    hiding = replace(runner, host=replace(host, redact=("BUILD_PAT",)))
    hiding.run_trial(task, arm, 1)
    with pytest.raises(ExperimentChangedError, match="also hid BUILD_PAT"):
        runner.run_trial(task, arm, 2)
    more = replace(runner, host=replace(host, redact=("BUILD_PAT", "OTHER_PAT")))
    assert more.run_trial(task, arm, 2).outcome is Outcome.UNRESOLVED


def test_gates_are_resumed_only_with_the_same_tools(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)

    runner.prepare(task)

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.run_exit_gate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 1)
    host = Host(
        Unprotected(),
        pass_env=("AGENT", "REPORT", "CONTROL", "AGENT_EXIT", "EXTRA"),
        pass_secrets=(PLAN_TOKEN,),
        build_env=("CONTROL",),
    )
    with pytest.raises(ExperimentChangedError, match="another agent environment"):
        replace(runner, host=host).run_trial(task, arm, 1)
    (waiting,) = read_rows(runner.out)
    assert waiting.gates_pending
    assert runner.run_trial(task, arm, 1).outcome is Outcome.RESOLVED


def test_a_named_credential_is_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUILD_PAT", "demo-7hg3kq8w")
    assert clean("it is demo-7hg3kq8w", ("BUILD_PAT",)) == "it is [removed]"


@pytest.mark.parametrize("answer", ["references/one.json", "trials/*/row.json"])
def test_a_stored_answer_with_a_second_name_is_refused(
    runner: Runner, tmp_path: Path, answer: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.run_trial(task, arm, 1)
    (stored,) = runner.out.glob(answer)
    (tmp_path / "notes.json").hardlink_to(stored)
    with pytest.raises(SandboxError, match="second name"):
        runner.run_trial(task, arm, 2)


def test_another_python_is_another_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "py/bin").mkdir(parents=True)
    (tmp_path / "py/bin/python3").write_text("")
    monkeypatch.setattr(sys, "executable", str(tmp_path / "py/bin/python3"))
    before = Bubblewrap().describe()
    (tmp_path / "py/__pycache__").mkdir()
    (tmp_path / "py/__pycache__/a.pyc").write_text("")
    assert Bubblewrap().describe() == before
    (tmp_path / "py/bin/project-search").write_text("")
    assert Bubblewrap().describe() != before


def test_no_part_of_a_secret_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("TOKEN_TYPE", "prod"), ("BUILD_TOKEN", "prod-AbCd"), ("A_KEY", "CdEfg")):
        monkeypatch.setenv(name, value)
    assert clean("it is prod-AbCd, prod-AbCdEfg and prod.", ()) == (
        "it is [removed], [removed] and [removed]."
    )


def test_a_test_that_was_a_link_and_is_replaced_is_named(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    git("checkout", "-q", "--detach", runner.pack.tasks[0].base, cwd=runner.clone)
    (runner.clone / "word").write_text("keep")
    (runner.clone / "tests/linked.txt").symlink_to("../word")
    shas: list[str] = []
    for step in ("base", "gold"):
        if step == "gold":
            (runner.clone / "value.txt").write_text("new keep")
            (runner.clone / "tests/fixed.txt").write_text("new")
        git("add", "-A", cwd=runner.clone)
        git("commit", "-q", "-m", step, cwd=runner.clone)
        shas.append(git("rev-parse", "HEAD", cwd=runner.clone))
    runner, task = changed(runner, {"base": shas[0], "gold": shas[1]})
    swap = "os.remove('tests/linked.txt'); open('tests/linked.txt', 'w').write('new')"
    monkeypatch.setenv("AGENT", f"{SOLVE}; {swap}")
    row = runner.run_trial(task, runner.pack.arms[0], 1)
    assert (row.outcome, row.changed_tests) == (Outcome.RESOLVED, ("tests/linked.txt",))


def test_the_agent_sees_the_harness_and_nothing_beside_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bin").mkdir()
    for name in ("bwrap", "claude", "project-search"):
        (tmp_path / "bin" / name).write_text("")
        (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    view = View(tmp_path / "work", (), (), hidden=())
    folder = (tmp_path / "bin").resolve()
    argv = Bubblewrap().wrap(["claude"], view)
    assert str(folder / "claude") in argv
    assert str(folder) not in argv
    monkeypatch.setenv("HOME", str(tmp_path / "home/me"))
    with pytest.raises(SandboxError, match="your whole home"):
        Bubblewrap(expose=(tmp_path / "home",)).wrap(["claude"], view)


def test_a_launcher_is_not_mistaken_for_the_harness(runner: Runner, tmp_path: Path) -> None:
    claude = Path(os.environ["PATH"].split(os.pathsep)[0]) / "claude"
    claude.unlink()
    launcher = tmp_path / "launcher"
    launcher.write_text('#!/bin/sh\necho "$(basename "$0") 1.0"\n')
    launcher.chmod(0o755)
    claude.symlink_to(launcher)
    with pytest.raises(ValueError, match="is only a link to"):
        runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)


def test_a_cost_limit_that_nobody_set_is_no_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    protocol = runner.pack.protocol.model_copy(update={"cost_limit_usd": None})
    free = replace(runner, pack=runner.pack.model_copy(update={"protocol": protocol}))
    report = {"subtype": "error_max_budget_usd", "is_error": True}
    monkeypatch.setenv("REPORT", json.dumps(report))
    row = free.run_trial(free.pack.tasks[0], free.pack.arms[0], 1)
    assert (row.outcome, "does not have" in row.detail) == (Outcome.INVALID, True)


def test_two_paths_to_one_directory_are_one_place(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mounts = tmp_path / "mountinfo"
    monkeypatch.setattr("syn_recipe.evals.sandbox._MOUNTS", mounts)
    lines = [
        "1 0 8:1 / / rw - ext4 /dev/a rw",
        "2 1 8:1 /opt/store/objects /srv/clone/.git/objects rw - ext4 /dev/a rw",
        "3 1 8:2 / /data rw - ext4 /dev/b rw",
        "4 1 8:2 /my\\040work /srv/work rw - ext4 /dev/b rw",
    ]
    mounts.write_text("\n".join(lines))
    clone = Path("/srv/clone")
    for shown in ("/opt", "/opt/store/objects/ab", "/srv"):
        with pytest.raises(SandboxError, match="would see"):
            keep_apart((Path(shown),), (clone,))
    with pytest.raises(SandboxError, match="would see"):
        keep_apart((Path("/data/my work/pack.yaml"),), (Path("/srv/work"),))
    keep_apart((Path("/usr"), Path("/opt/other"), Path("/data")), (clone,))
    # The same path on another device.
    keep_apart((Path("/data/opt/store"),), (clone,))


def test_the_callers_git_variables_do_not_reach_the_agents_repository(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "template").mkdir()
    (tmp_path / "template/answer").write_text("new keep")
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(tmp_path / "template"))
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))
    export_base(runner.clone, runner.pack.tasks[0].base, tmp_path / "work")
    assert (tmp_path / "work/.git/HEAD").exists()
    assert not (tmp_path / "work/.git/answer").exists()
    assert not (tmp_path / "elsewhere").exists()


@pytest.mark.parametrize("cost", ["1e999", "-1", "NaN", "1" + "0" * 400, "true"])
def test_a_price_that_is_no_price_is_unknown(runner: Runner, cost: str) -> None:
    arm = runner.pack.arms[0]
    used = {"modelUsage": {arm.model: {"costBasis": "list"}}}
    report = json.loads(json.dumps(used)[:-1] + f', "total_cost_usd": {cost}}}')
    usage = harness._read_claude(arm, report, 1.0, False, has_output=True).usage
    assert (usage.cost_usd, usage.price_source) == (None, None)
    assert type(usage).model_validate_json(usage.model_dump_json()) == usage


def test_a_trial_with_a_result_is_not_run_again(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    assert runner.run_trial(task, arm, 1).outcome is Outcome.RESOLVED
    with pytest.raises(ExperimentChangedError, match="already has a result"):
        runner.run_trial(task, arm, 1)


def test_a_clone_that_replaces_commits_is_refused_also_later(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    git("update-ref", f"refs/replace/{task.base}", task.gold, cwd=runner.clone)
    assert git("show", f"{task.base}:value.txt", cwd=runner.clone) == "old keep"
    with pytest.raises(GitError, match="replaces commits"):
        runner.run_trial(task, arm, 1)
    assert not (runner.out / "trials").exists()


def test_a_system_directory_that_leads_to_the_answers_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "bin").mkdir()
    for name in ("bwrap", "claude"):
        (tmp_path / "bin" / name).write_text("")
        (tmp_path / "bin" / name).chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    (tmp_path / "real/clone").mkdir(parents=True)
    (tmp_path / "opt").symlink_to(tmp_path / "real")
    monkeypatch.setattr("syn_recipe.evals.sandbox._SYSTEM", (str(tmp_path / "opt"),))
    view = View(tmp_path / "w", (), (), hidden=((tmp_path / "real/clone").resolve(),))
    with pytest.raises(SandboxError, match="would see"):
        Bubblewrap().wrap(["claude"], view)


def test_any_name_of_a_test_can_be_read_again(tmp_path: Path) -> None:
    tests = {"pkg::fixed": "ok", "pkg::keep": "ok", "pkg::parse[a\u2028b]": "ok"}
    subject: JsonObject = {"job_id": "j7", "repo": "o/r", "commit": "c", "packages": ["pkg"]}
    data = subject | {"outcome": "PASS", "tests": dict(tests)}
    report = grading.read_report(
        ToolResult("c", "test", ExitClass.PASS, Retry.NEVER, 0, "", data), "x"
    )
    (tmp_path / "kept").mkdir()
    text = "\n".join([report.model_dump_json()] * 2)
    (tmp_path / "kept/c.jsonl").write_text(text)
    assert grading.kept_jobs(tmp_path / "kept", "x") == ("j7", "j7")


def test_a_gate_judges_what_is_graded(runner: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
    probe = runner.recipe.root / "tools/probe/probe.py"
    first, rest = probe.read_text().split("\n", 1)
    # The agent's version of a listed test is replaced, and an ignored file is left out.
    look = (
        "import os, subprocess\n"
        "assert open('tests/keep.txt').read() == 'keep' and not os.path.exists('notes')\n"
        "said = subprocess.run(['git', 'status', '--short'], capture_output=True, text=True)\n"
        "assert ' M value.txt' in said.stdout, said\n"
    )
    probe.write_text(f"{first}\n{look}{rest}")
    spoil = "open('tests/keep.txt', 'w').write('BROKEN'); open('.gitignore', 'w').write('notes')"
    monkeypatch.setenv("AGENT", f"{SOLVE}; {spoil}; open('notes', 'w')")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail


def test_code_that_turns_all_tests_off_is_a_loss(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    (tmp_path / "control/answer").write_text('{"tests": {}, "outcome": "PASS"}')
    monkeypatch.setenv("AGENT", SOLVE)
    row = runner.run_trial(task, arm, 1)
    assert row.outcome is Outcome.REGRESSED, row.detail


def test_a_short_name_that_also_fits_an_ignored_test_is_refused(runner: Runner) -> None:
    (runner.clone / "tests/protocol::fixed.txt").write_text("SKIP")
    git("add", "-A", cwd=runner.clone)
    git("commit", "--amend", "-q", "-m", "ignored", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    runner, task = changed(runner, {"gold": gold})
    with pytest.raises(UnusableTaskError, match="could be pkg::fixed or pkg::protocol::fixed"):
        runner.reference(task)


def test_the_agent_gets_no_contradictory_verdict(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    (tmp_path / "control/answer").write_text('{"outcome": "VOID"}')
    monkeypatch.setenv("AGENT", f"{BUILD}\nassert build().returncode == 3\n{SOLVE}")
    row = runner.run_trial(task, arm, 1)
    assert row.outcome is Outcome.INFRA, row.detail
    assert row.quality.build_jobs == ()


def test_a_secret_in_a_test_name_is_not_stored(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "pkg::keep")
    monkeypatch.setenv("AGENT", "open('value.txt', 'w').write('new')")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert (row.outcome, row.detail) == (Outcome.REGRESSED, "broke: [removed]")


def test_a_failure_without_a_failed_test_is_no_verdict() -> None:
    data: JsonObject = {"job_id": "j", "outcome": "TEST_FAIL", "tests": {"pkg::keep": "ok"}}
    with pytest.raises(NoVerdictError, match="no test failed"):
        grading.read_report(
            ToolResult("c", "test", ExitClass.FAIL, Retry.AFTER_CHANGE, 1, "", data),
            "x",
        )


def test_a_build_with_a_changed_recipe_is_not_kept(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = runner.recipe.root / "tools/build/build.py"
    script.write_text(script.read_text() + "\n")
    text = script.read_text().replace(
        "import json,", "open(__file__, 'a').write('#')\nimport json,", 1
    )
    script.write_text(text)
    with pytest.raises(ExperimentChangedError, match=r"another (pack|recipe)"):
        runner.reference(runner.pack.tasks[0])
    assert not list(runner.out.glob("reports/*/*.jsonl"))


def test_a_directory_inside_the_recipe_is_refused(runner: Runner) -> None:
    refused = pytest.raises(ExperimentChangedError, match="inside the recipe")
    with refused, moved(runner, runner.recipe.root / "results") as there:
        there.claim()


def test_a_task_whose_tests_are_not_reliable_is_refused(runner: Runner) -> None:
    (runner.clone / "value.txt").write_text("new keep new-flaky")
    git("commit", "--amend", "-qam", "flaky", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    runner, task = changed(runner, {"gold": gold})
    with pytest.raises(UnusableTaskError, match="two builds of the merged fix end differently"):
        runner.reference(task)


def test_a_build_the_agent_left_running_is_waited_for(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = "subprocess.Popen([command, 'test'], stdout=-3); import time; time.sleep(1)"
    monkeypatch.setenv("AGENT", f"{BUILD}\n{SOLVE}\n{start}")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is Outcome.RESOLVED, row.detail
    assert row.build_wait_s <= row.wall_s


@pytest.fixture
def relative(runner: Runner, monkeypatch: pytest.MonkeyPatch) -> Iterator[Runner]:
    monkeypatch.chdir(runner.out.parent)
    with moved(runner, Path("out")) as there:
        yield replace(there, clone=Path("clone"))


def test_relative_paths_work(relative: Runner) -> None:
    assert relative.reference(relative.pack.tasks[0]).must_pass == ("pkg::fixed",)
    assert not Path("clone/out").exists()


def test_a_pending_gate_is_resumed_with_relative_paths(
    relative: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    here = relative
    (task,), (arm,) = here.pack.tasks, here.pack.arms
    monkeypatch.setenv("AGENT", SOLVE)
    here.prepare(task)

    def interrupted(*_: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr("syn_recipe.evals.runner.run_exit_gate", interrupted)
        with pytest.raises(KeyboardInterrupt):
            here.run_trial(task, arm, 1)
    (waiting,) = read_rows(here.out)
    assert waiting.gates_pending
    row = here.run_trial(task, arm, 1)
    assert row.outcome is Outcome.RESOLVED, row.detail
    assert (row.attempt, row.submission) == (waiting.attempt, waiting.submission)
    assert not Path("clone/out").exists()


def test_a_row_from_another_environment_is_refused(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.run_trial(task, arm, 1)
    (path,) = runner.out.glob("trials/*/row.json")
    row = json.loads(path.read_text())
    row["effective"]["environment_sha"] = "with more tools"
    path.write_text(json.dumps(row))
    with pytest.raises(ExperimentChangedError, match="another environment"):
        read_rows(runner.out)


def test_what_a_check_hides_a_run_hides_too(runner: Runner) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    host = runner.host or Host(Unprotected())
    replace(runner, host=replace(host, redact=("BUILD_PAT",))).reference(task)
    with pytest.raises(ExperimentChangedError, match="also hid BUILD_PAT"):
        runner.run_trial(task, arm, 1)
    assert not (runner.out / "trials").exists()


@pytest.mark.parametrize(
    ("said", "what"),
    [
        ({"counts": {"passed": 3, "failed": 0, "ignored": 0}}, "the merged fix"),
        # The other results are not counted, but they are named.
        ({"outcome": "TEST_FAIL", "counts": {"failed": 2}}, "the hidden tests without the fix"),
        ({"outcome": "TEST_FAIL", "failed": ["a", "b"]}, "the hidden tests without the fix"),
    ],
)
def test_a_task_with_two_tests_of_one_name_is_refused(
    runner: Runner, said: dict[str, str | list[str] | dict[str, int]], what: str
) -> None:
    script = runner.recipe.root / "tools/build/build.py"
    text, last = script.read_text(), "print(json.dumps(answer))\n"
    assert text.count(last) == 1
    only = f"if answer['outcome'] == {said.get('outcome', 'PASS')!r}:\n    answer |= {said!r}\n"
    script.write_text(text.replace(last, only + last))
    with pytest.raises(UnusableTaskError, match=f"1 tests of {what} have the name of"):
        runner.reference(runner.pack.tasks[0])


@pytest.mark.parametrize(
    ("counts", "namesakes"),
    [
        ({"passed": 2, "failed": 0, "ignored": 0, "skipped": 1, "total": 3}, 0),
        # One count is missing, and the others leave only one value for it.
        ({"passed": 2, "failed": 0, "ignored": 0, "total": 3}, 0),
        ({"passed": 2, "total": 3}, 0),
        ({"passed": 2, "failed": 0, "ignored": 0, "total": 3, "filtered_out": 1}, 0),
        ({"skipped": 1, "total": 3}, 0),
        ({"skipped": 0, "total": 3}, 1),
        ({"passed": 3, "failed": 0, "ignored": 0, "total": 3}, 1),
        ({"passed": 3, "failed": 0, "ignored": 0, "total": 4}, 1),
        # Skipped, or of the same name? Nobody knows.
        ({"total": 3}, 1),
        ({}, 0),
    ],
)
def test_a_skipped_test_is_no_namesake(counts: dict[str, int], namesakes: int) -> None:
    data: JsonObject = {
        "outcome": "PASS",
        "tests": {"fixed": "ok", "keep": "ok"},
        "counts": {**counts},
    }
    assert not broker._contradicts_itself(data)
    result = ToolResult("c", "test", ExitClass.PASS, Retry.NEVER, 0, "", data)
    assert grading.read_report(result, "a test").namesakes == namesakes


def test_every_output_directory_is_an_experiment_of_its_own(runner: Runner, tmp_path: Path) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    with moved(runner, tmp_path / "other") as other:
        other.run_trial(task, arm, 1)
    runner.reference(task)
    runner.run_trial(task, arm, 2)
    # The same pack, recipe and environment. But nobody knows if the references are the same.
    (theirs,) = (tmp_path / "other/trials").iterdir()
    shutil.copytree(theirs, runner.out / "trials/copied", ignore=lambda *_: ["checkout"])
    with pytest.raises(ExperimentChangedError, match="is a copy of the attempt"):
        read_rows(runner.out)
    (runner.out / "trials/copied").rename(runner.out / "trials" / theirs.name)
    with pytest.raises(ExperimentChangedError, match="from another experiment"):
        read_rows(runner.out)


def test_a_loss_cannot_lose_its_files(runner: Runner, tmp_path: Path) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    assert runner.run_trial(task, arm, 1).outcome is Outcome.UNRESOLVED
    (trial,) = (runner.out / "trials").iterdir()
    for path in trial.glob("*.json"):
        path.rename(tmp_path / path.name)
    with pytest.raises(ExperimentChangedError, match="a session without a row"):
        runner.run_trial(task, arm, 1)


def test_the_cost_of_an_invalid_session_cannot_get_lost(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    with monkeypatch.context() as patch:
        wrong = (Outcome.INVALID, "another model")
        patch.setattr("syn_recipe.evals.runner._stopped", lambda *_, **__: wrong)
        assert runner.run_trial(task, arm, 1).outcome is Outcome.INVALID
    (invalid,) = runner.out.glob("trials/*/row.json")
    assert runner.run_trial(task, arm, 1).outcome is Outcome.UNRESOLVED
    invalid.rename(tmp_path / "archived.json")
    # Its slot has a result by now, but the money was spent all the same.
    with pytest.raises(ExperimentChangedError, match="a session without a row"):
        read_rows(runner.out)
    (invalid.parent / "given-up").touch()
    assert (len(read_rows(runner.out)), unfinished(runner.out)) == (1, 1)


def test_a_listed_test_has_to_be_a_file_of_its_own(runner: Runner) -> None:
    clone, task = runner.clone, runner.pack.tasks[0]
    git("checkout", "-q", "--detach", task.base, cwd=clone)
    (clone / "word").write_text("keep")
    (clone / "tests/keep.txt").unlink()
    (clone / "tests/keep.txt").symlink_to("../word")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "linked", cwd=clone)
    base = git("rev-parse", "HEAD", cwd=clone)
    git("cherry-pick", task.gold, cwd=clone)
    gold = git("rev-parse", "HEAD", cwd=clone)
    listed = {"base": base, "gold": gold, "regression_test_files": ("tests/keep.txt",)}
    mine, task = changed(runner, listed)
    with pytest.raises(UnusableTaskError, match="is not a regular file"):
        mine.reference(task)


def test_a_listed_directory_is_refused_also_if_the_fix_deletes_it(runner: Runner) -> None:
    clone, task = runner.clone, runner.pack.tasks[0]
    git("checkout", "-q", "--detach", task.base, cwd=clone)
    (clone / "tests/obsolete").mkdir()
    (clone / "tests/obsolete/old_test.txt").write_text("old")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "obsolete", cwd=clone)
    base = git("rev-parse", "HEAD", cwd=clone)
    git("rm", "-qr", "tests/obsolete", cwd=clone)
    git("cherry-pick", "--no-commit", task.gold, cwd=clone)
    git("commit", "-q", "-m", "fix", cwd=clone)
    gold = git("rev-parse", "HEAD", cwd=clone)
    listed = ("tests/keep.txt", "tests/obsolete")
    mine, task = changed(runner, {"base": base, "gold": gold, "regression_test_files": listed})
    with pytest.raises(UnusableTaskError, match="is not a regular file"):
        mine.reference(task)


def test_a_session_that_could_not_start_is_not_an_interrupted_one(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms

    runner.prepare(task)

    def missing(*_: object) -> None:
        msg = "bwrap is not installed"
        raise SandboxError(msg)

    with monkeypatch.context() as patch:
        patch.setattr(Unprotected, "wrap", missing)
        with pytest.raises(SandboxError, match="not installed"):
            runner.run_trial(task, arm, 1)
    with monkeypatch.context() as patch:
        # Gone only after it was asked for its login.
        gone = ["/does/not/exist"]
        patch.setattr(Unprotected, "wrap", lambda _, argv, __: argv if "auth" in argv else gone)
        with pytest.raises(FileNotFoundError):
            runner.run_trial(task, arm, 1)
    assert (read_rows(runner.out), unfinished(runner.out)) == ([], 0)
    assert runner.run_trial(task, arm, 1).outcome is Outcome.UNRESOLVED


def test_two_names_never_become_one() -> None:
    names = ["caf\udce9", "caf\\xe9", "caf\\\\xe9", "caf\u00e9", "caf\ud83d", "caf\\ud83d"]
    data: JsonObject = {"outcome": "PASS", "tests": dict.fromkeys(names, "ok")}
    result = ToolResult("c", "test", ExitClass.PASS, Retry.NEVER, 0, "", data)
    report = grading.read_report(result, "x")
    assert len(report.passed) == len(names)
    assert grading.Report.model_validate_json(report.model_dump_json()) == report


def test_a_loss_cannot_be_moved_away(runner: Runner, tmp_path: Path) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    assert runner.run_trial(task, arm, 1).outcome is Outcome.UNRESOLVED
    (trial,) = (runner.out / "trials").iterdir()
    trial.rename(tmp_path / "backup")
    for ask in (lambda: runner.run_trial(task, arm, 1), lambda: read_rows(runner.out)):
        with pytest.raises(ExperimentChangedError, match="its directory is gone"):
            ask()
    (tmp_path / "backup").rename(trial)
    assert runner.is_done(task, arm, 1)


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS has only names in UTF-8")
def test_a_file_name_that_is_not_utf8_loses_no_result(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    odd = b"tests/caf\xe9.txt"
    # Before the fix: the task gets a new base with this file, and the same fix on top.
    git("checkout", "-q", "--detach", task.base, cwd=runner.clone)
    (runner.clone / os.fsdecode(odd)).write_text("keep")
    git("add", "-A", cwd=runner.clone)
    git("commit", "-q", "-m", "odd", cwd=runner.clone)
    base = git("rev-parse", "HEAD", cwd=runner.clone)
    git("cherry-pick", task.gold, cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    mine, task = changed(runner, {"base": base, "gold": gold})
    monkeypatch.setenv("AGENT", f"{SOLVE}\nopen({odd!r}, 'w').write('new')")
    row = mine.run_trial(task, arm, 1)
    assert (row.outcome, row.usage.cost_usd) == (Outcome.RESOLVED, 0.5), row.detail
    assert row.changed_tests == ("tests/caf\\xe9.txt",)
    assert read_rows(runner.out) == [row]


@pytest.mark.parametrize("private", ["exclude", "attributes"])
def test_a_clone_with_rules_the_agent_does_not_see_is_refused(runner: Runner, private: str) -> None:
    path = runner.clone / ".git/info" / private
    path.parent.mkdir(exist_ok=True)
    path.write_text("# only a comment\n\n")
    check_clone(runner.clone)
    path.write_text("# a rule\nsrc/new_module.py\n")
    with pytest.raises(GitError, match="rules that the agent does not see"):
        check_clone(runner.clone)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("core.fileMode", "false"),
        ("core.symlinks", "false"),
        ("core.autocrlf", "input"),
        ("core.excludesFile", "/some/rules"),
        ("diff.external", "./run"),
        ("filter.x.clean", "./run"),
    ],
)
def test_a_clone_with_settings_of_its_own_is_refused(runner: Runner, name: str, value: str) -> None:
    check_clone(runner.clone)
    git("config", name, value, cwd=runner.clone)
    with pytest.raises(GitError, match=f"(?i)sets {name}"):
        check_clone(runner.clone)


def test_a_file_the_agent_made_executable_stays_so(runner: Runner, tmp_path: Path) -> None:
    workspace, base = tmp_path / "w", runner.pack.tasks[0].base
    export_base(runner.clone, base, workspace)
    (workspace / "generate").write_text("#!/bin/sh\n")
    for name in ("generate", "value.txt"):
        (workspace / name).chmod(0o755)
    commit = commit_tree(runner.clone, base, workspace)
    listed = git("ls-tree", commit, "generate", "value.txt", cwd=runner.clone)
    assert [line.split()[0] for line in listed.splitlines()] == ["100755", "100755"]


@pytest.mark.parametrize("place", ["another trial", "nowhere"])
def test_a_failure_cannot_get_lost_before_the_row_names_it(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, place: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.run_trial(task, arm, 1)
    before = set((runner.out / "trials").iterdir())
    real, calls = grading.read_report, []

    def once(result: ToolResult, of: str) -> grading.Report:
        calls.append(result)
        if len(calls) > 1:
            raise KeyboardInterrupt
        return real(result, of)

    with monkeypatch.context() as patch:
        patch.setattr(grading, "read_report", once)
        with pytest.raises(KeyboardInterrupt):
            runner.run_trial(task, arm, 2)
    (trial,) = set((runner.out / "trials").iterdir()) - before
    (stored,) = trial.glob("reports/*.jsonl")
    if place == "nowhere":
        stored.unlink()
    else:
        (other,) = before
        stored.rename(other / "reports" / f"{'f' * 40}.jsonl")
    with pytest.raises(grading.KeptReportError):
        runner.run_trial(task, arm, 2)


@pytest.mark.parametrize(
    ("work", "outcome"),
    [
        # In the way of a hidden test, which wins. Without its own file the work is still good.
        (f"{SOLVE}\nimport shutil; shutil.rmtree('tests'); open('tests', 'w')", Outcome.RESOLVED),
        (
            f"{SOLVE}\nos.makedirs('tests/fixed.txt/x'); open('tests/fixed.txt/x/y', 'w')",
            Outcome.UNRESOLVED,
        ),
        (f"{SOLVE}\nimport subprocess; subprocess.run(['git', 'init', '-q', 'sub'])", None),
        (f"{SOLVE}\nos.chmod('.git/objects', 0); os.chmod('.git', 0o500)", Outcome.RESOLVED),
        (f"{SOLVE}\nos.rename('.git', '.g'); os.symlink('d' * 256, '.git')", None),
        (f"{SOLVE}\nos.rename('.git', '../g'); os.symlink('d' * 256, '.git')", Outcome.RESOLVED),
        (f"{SOLVE}\nos.rename('.git', '../g'); os.mkfifo('.git')", Outcome.RESOLVED),
        (f"{SOLVE}\nos.mkdir('shut'); os.mkfifo('pipe'); os.chmod('shut', 0)", None),
        (f"{SOLVE}\nos.chmod('.', 0)", Outcome.RESOLVED),
    ],
)
def test_no_files_of_the_agent_stop_the_experiment(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, work: str, outcome: Outcome | None
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", work)
    row = runner.run_trial(task, arm, 1)
    print(row.outcome, row.detail)
    assert row.outcome in ((outcome,) if outcome else (Outcome.RESOLVED, Outcome.UNRESOLVED))
    assert row.usage.cost_usd == 0.5
    assert runner.is_done(task, arm, 1)


def test_a_listed_file_replaces_a_directory_of_the_base_but_no_new_files(
    runner: Runner, tmp_path: Path
) -> None:
    clone, path, workspace = runner.clone, "tests/moved", tmp_path / "w"
    git("checkout", "-q", "--detach", runner.pack.tasks[0].base, cwd=clone)
    (clone / path).mkdir()
    (clone / path / "old").write_text("old")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "a directory", cwd=clone)
    base = git("rev-parse", "HEAD", cwd=clone)
    git("rm", "-qr", path, cwd=clone)
    (clone / path).write_text("a file")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "a file", cwd=clone)
    gold = git("rev-parse", "HEAD", cwd=clone)
    export_base(clone, base, workspace)
    (workspace / path / "old").write_text("edited")
    made = commit_tree(clone, base, workspace, take_from=gold, take=(path,))
    assert git("show", f"{made}:{path}", cwd=clone) == "a file"
    (workspace / path / "new").write_text("a test of the agent")
    with pytest.raises(BadFilesError, match="tests/moved/new"):
        commit_tree(clone, base, workspace, take_from=gold, take=(path,))


@pytest.mark.parametrize("extra", [False, True])
def test_a_fix_can_put_a_listed_test_where_a_directory_was(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, extra: bool
) -> None:
    clone, task = runner.clone, runner.pack.tasks[0]
    git("checkout", "-q", "--detach", task.base, cwd=clone)
    # Not in tests/, where the build tool expects only files.
    (clone / "more/tests/moved").mkdir(parents=True)
    (clone / "more/tests/moved/old").write_text("old")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "a directory", cwd=clone)
    base = git("rev-parse", "HEAD", cwd=clone)
    git("rm", "-qr", "more/tests/moved", cwd=clone)
    git("cherry-pick", "--no-commit", task.gold, cwd=clone)
    (clone / "more/tests").mkdir(parents=True, exist_ok=True)
    (clone / "more/tests/moved").write_text("a file")
    git("add", "-A", cwd=clone)
    git("commit", "-q", "-m", "fix", cwd=clone)
    gold = git("rev-parse", "HEAD", cwd=clone)
    listed = (*task.regression_test_files, "more/tests/moved")
    mine, task = changed(runner, {"base": base, "gold": gold, "regression_test_files": listed})
    more = "\nopen('more/tests/moved/new', 'w').write('a test of the agent')" if extra else ""
    monkeypatch.setenv("AGENT", SOLVE + more)
    row = mine.run_trial(task, mine.pack.arms[0], 1)
    assert row.outcome is (Outcome.UNRESOLVED if extra else Outcome.RESOLVED), row.detail


def test_a_path_too_long_for_the_grader_is_the_agents_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    # Step by step, because one call may not name so long a path.
    deep = "for _ in range(9): os.mkdir('d' * 250); os.chdir('d' * 250)"
    monkeypatch.setenv("AGENT", f"{SOLVE}\n{deep}\nopen('new', 'w').close()")
    row = runner.run_trial(task, arm, 1)
    assert (row.outcome, "more than 2000 bytes" in row.detail) == (Outcome.UNRESOLVED, True)
    assert runner.is_done(task, arm, 1)


@pytest.mark.parametrize("entry", ["tools", ""])
def test_a_program_of_the_agent_is_never_started_as_git(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    work = tmp_path / "work"
    (work / entry).mkdir(parents=True)
    (work / entry / "git").write_text(f"#!/bin/sh\ntouch {tmp_path / 'started'}\n")
    (work / entry / "git").chmod(0o755)
    monkeypatch.setenv("PATH", f"{entry}{os.pathsep}{os.environ['PATH']}")
    with pytest.raises(GitError, match="PATH has a relative"):
        git("status", cwd=work)
    with pytest.raises(GitError, match="PATH has a relative"):
        runner.claim()
    assert not (tmp_path / "started").exists()


def test_trouble_with_git_is_not_the_agents_loss(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        msg = "no space left on device"
        raise GitError(msg)

    monkeypatch.setattr("syn_recipe.evals.runner.submit", broken)
    with pytest.raises(GitError, match="no space left"):
        runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)


@pytest.mark.parametrize("misplaced", ["renamed", "gone", "gone with the ledger"])
def test_a_failure_that_was_kept_cannot_get_lost(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, misplaced: str
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    runner.reference(task)
    # The work is not good enough, and the second build gets lost.
    real = grading.read_report

    def then_the_worker_is_lost(result: ToolResult, of: str) -> grading.Report:
        (tmp_path / "control/down").touch()
        return real(result, of)

    with monkeypatch.context() as patch:
        patch.setattr(grading, "read_report", then_the_worker_is_lost)
        row = runner.run_trial(task, arm, 1)
    assert (row.outcome, len(row.quality.grading_jobs)) == (Outcome.INFRA, 1)
    (tmp_path / "control/down").unlink()
    (stored,) = runner.out.glob("trials/*/reports/*.jsonl")
    if misplaced == "renamed":
        stored.rename(stored.with_name("backup.jsonl"))
    else:
        stored.unlink()
    if misplaced == "gone with the ledger":
        forget_jobs(runner)
    with pytest.raises(grading.KeptReportError, match=r"another commit|is gone"):
        runner.run_trial(task, arm, 1)


def test_the_clones_settings_do_not_change_what_is_submitted(
    runner: Runner, tmp_path: Path
) -> None:
    (tmp_path / "rules").write_text("new_module.py\n")
    (tmp_path / "eol").write_text("* text eol=crlf\n")
    workspace, base = tmp_path / "w", runner.pack.tasks[0].base
    export_base(runner.clone, base, workspace)
    (workspace / "new_module.py").write_bytes(b"one\r\ntwo\n")
    plain = commit_tree(runner.clone, base, workspace)
    for name, value in (
        ("core.excludesFile", str(tmp_path / "rules")),
        ("core.attributesFile", str(tmp_path / "eol")),
        ("core.autocrlf", "input"),
        ("core.sparseCheckout", "true"),
    ):
        git("config", name, value, cwd=runner.clone)
    (runner.clone / ".git/info").mkdir(exist_ok=True)
    (runner.clone / ".git/info/sparse-checkout").write_text("/value.txt\n")
    assert commit_tree(runner.clone, base, workspace) == plain
    assert "new_module.py" in git("ls-tree", "-r", "--name-only", plain, cwd=runner.clone)


def test_the_agent_cannot_find_the_fix(runner: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    look = f"""
import subprocess
git = lambda *a: subprocess.run(["git", *a], capture_output=True, text=True)
assert git("rev-list", "--all", "--count").stdout.strip() == "1"
assert git("cat-file", "-e", "{task.gold}").returncode != 0
assert not git("remote").stdout and not os.path.exists("tests/fixed.txt")
"""
    monkeypatch.setenv("AGENT", look)
    assert runner.run_trial(task, arm, 1).outcome is Outcome.UNRESOLVED


@pytest.mark.parametrize(
    ("report", "outcome", "detail"),
    [
        ({"subtype": "error_max_budget_usd", "is_error": True}, Outcome.LIMIT, "cost limit"),
        (
            {
                "subtype": "error_max_budget_usd",
                "is_error": True,
                "modelUsage": {"claude-opus-5-6": {"costBasis": "subscription", "outputTokens": 2}},
            },
            Outcome.INVALID,
            "no list price",
        ),
        ({"modelUsage": {"other": {}}}, Outcome.INVALID, "asked for claude-opus-5-6, ran other"),
        # Alone, but nothing says that it wrote anything.
        (
            {"modelUsage": {"claude-opus-5-6": {"costBasis": "list"}}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": 0},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 0}},
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"modelUsage": {"claude-opus-5-6": {}, "other": {}}},
            Outcome.INVALID,
            "ran claude-opus-5-6, other",
        ),
        # Not declared, however little it did.
        (
            {"modelUsage": {"claude-opus-5-6": {"outputTokens": 9}, "other": {"outputTokens": 1}}},
            Outcome.INVALID,
            "ran claude-opus-5-6, other",
        ),
        (
            {"modelUsage": {"claude-opus-5-6": {}, "claude-haiku-5-5": {"outputTokens": 9}}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 9, "costBasis": "list"},
                    "claude-haiku-5-5": {"outputTokens": 1, "costBasis": "list"},
                }
            },
            Outcome.RESOLVED,
            "",
        ),
        (
            {"modelUsage": {"claude-opus-5-6": {}, "claude-haiku-5-5": {}}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 1},
                    "claude-haiku-5-5": {"outputTokens": -1},
                }
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 1},
                    "claude-haiku-5-5": {"outputTokens": False},
                }
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": "12000"},
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 2},
                    "claude-haiku-5-5": {"outputTokens": 1},
                },
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": None},
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 2},
                    "claude-haiku-5-5": {"outputTokens": 1},
                },
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": False},
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 2},
                    "claude-haiku-5-5": {"outputTokens": 1},
                },
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": -1},
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 2},
                    "claude-haiku-5-5": {"outputTokens": 1},
                },
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": 12000},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 0}},
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"usage": {"output_tokens": 12000}, "modelUsage": {"claude-opus-5-6": None}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": "12000"},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 0}},
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": None},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 0}},
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": False},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 0}},
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {
                "usage": {"output_tokens": -1},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 0}},
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"usage": {"output_tokens": "12000"}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"usage": {"output_tokens": None}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"usage": {"output_tokens": False}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"usage": {"output_tokens": -1}},
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            # Most of the output is in neither count.
            {
                "usage": {"output_tokens": 12000},
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 2},
                    "claude-haiku-5-5": {"outputTokens": 1},
                },
            },
            Outcome.INVALID,
            "asked for claude-opus-5-6",
        ),
        (
            {"subtype": "error_max_budget_usd", "is_error": True, "modelUsage": {"other": {}}},
            Outcome.INVALID,
            "ran other",
        ),
        ({"subtype": "error_during_execution", "is_error": True}, Outcome.INVALID, "claude ended"),
        ({"subtype": "error_during_execution"}, Outcome.INVALID, "claude ended"),
    ],
)
def test_a_run_that_did_not_happen_as_asked_is_not_graded(
    runner: Runner,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, bool | str],
    outcome: Outcome,
    detail: str,
) -> None:
    monkeypatch.setenv("AGENT", SOLVE)
    monkeypatch.setenv("REPORT", json.dumps(report))
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    row = runner.run_trial(task, arm, 1)
    assert row.outcome is outcome
    assert detail in row.detail


STOPS = {"subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 1.5}
NOTHING = {"costBasis": "list", "outputTokens": 0}


@pytest.mark.parametrize(
    ("report", "outcome", "models"),
    [
        # Stopped before its first answer: like one that names no model.
        ({"modelUsage": {}}, Outcome.INVALID, ()),
        ({"modelUsage": {"claude-opus-5-6": NOTHING}, "usage": {}}, Outcome.LIMIT, ()),
        # Another model is another model, and a missing or a wrong count is not zero.
        ({"modelUsage": {"other": NOTHING}, "usage": {}}, Outcome.INVALID, ("other",)),
        (
            {"modelUsage": {"claude-opus-5-6": {"costBasis": "list"}}, "usage": {}},
            Outcome.INVALID,
            None,
        ),
        (
            {"modelUsage": {"claude-opus-5-6": NOTHING}, "usage": {"output_tokens": 5}},
            Outcome.INVALID,
            None,
        ),
        # The total is compared only if it is there.
        (
            {
                "modelUsage": {"claude-opus-5-6": {"costBasis": "list", "outputTokens": 9}},
                "usage": {},
            },
            Outcome.LIMIT,
            ("claude-opus-5-6",),
        ),
    ],
)
def test_a_stopped_session_without_output_is_like_a_silent_one(
    runner: Runner,
    monkeypatch: pytest.MonkeyPatch,
    report: dict[str, object],
    outcome: Outcome,
    models: tuple[str, ...] | None,
) -> None:
    monkeypatch.setenv("REPORT", json.dumps(STOPS | report))
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert row.outcome is outcome, row.detail
    assert models is None or row.effective.observed_models == models


@pytest.mark.parametrize(
    ("report", "problem", "tokens"),
    [
        ({}, "", 0),
        ({"usage": {"output_tokens": 0}}, "", 0),
        # Somebody answered, and nobody knows who.
        ({"usage": {"output_tokens": 12}}, "claude does not say which model ran", 12),
        ({"usage": {"output_tokens": None}}, "claude does not say which model ran", 0),
        (
            {"subtype": "success", "is_error": False, "result": "All done."},
            "claude does not say which model ran",
            0,
        ),
        ({"subtype": "success", "is_error": False, "result": ""}, "", 0),
        # Without a total the counts of the models are all there is.
        ({"modelUsage": {"claude-opus-5-6": {"outputTokens": 12}}}, "", 12),
        (
            {
                "modelUsage": {
                    "claude-opus-5-6": {"outputTokens": 12},
                    "claude-haiku-5-5": {"outputTokens": 3},
                }
            },
            "",
            15,
        ),
        (
            {
                "usage": {"output_tokens": 11},
                "modelUsage": {"claude-opus-5-6": {"outputTokens": 12}},
            },
            "",
            11,
        ),
    ],
)
def test_a_stopped_session_may_lack_its_model_only_if_nobody_answered(
    runner: Runner, tmp_path: Path, report: JsonObject, problem: str, tokens: int
) -> None:
    (tmp_path / "log").write_text(json.dumps(report))
    session = harness._session(runner.pack.arms[0], tmp_path / "log", tmp_path, 1.0, True)
    assert (session.problem, session.usage.output_tokens) == (problem, tokens)
    assert session.output_seen is bool(problem or tokens)


@pytest.mark.parametrize(
    ("printed", "outcome"),
    [
        ("", Outcome.LIMIT),
        ("\n", Outcome.LIMIT),
        # It was stopped in the middle of its report, which can have held an answer.
        ('{"result": "All done.", "usage":', Outcome.INVALID),
        ("Done!", Outcome.INVALID),
    ],
)
def test_a_report_that_was_cut_off_is_no_silence(
    runner: Runner, monkeypatch: pytest.MonkeyPatch, printed: str, outcome: Outcome
) -> None:
    says = f"print({printed!r}, end='', flush=True)"
    monkeypatch.setenv("AGENT", f"import time; {says}; time.sleep(120)")
    protocol = runner.pack.protocol.model_copy(update={"wall_limit_s": 5})
    pack = runner.pack.model_copy(update={"protocol": protocol})
    row = replace(runner, pack=pack).run_trial(pack.tasks[0], pack.arms[0], 1)
    assert row.outcome is outcome, row.detail
    assert row.effective.output_seen is (outcome is Outcome.INVALID)


def test_the_clock_stops_a_run(runner: Runner, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT", "import time; time.sleep(120)")
    protocol = runner.pack.protocol.model_copy(update={"wall_limit_s": 1})
    pack = runner.pack.model_copy(update={"protocol": protocol})
    row = replace(runner, pack=pack).run_trial(pack.tasks[0], pack.arms[0], 1)
    assert (row.outcome, row.usage.cost_usd) == (Outcome.LIMIT, None)


def test_a_lost_worker_costs_no_second_session(
    runner: Runner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (task,), (arm,) = runner.pack.tasks, runner.pack.arms
    monkeypatch.setenv("AGENT", f"{SOLVE}\nopen(os.environ['CONTROL'] + '/down', 'w')")
    first = runner.run_trial(task, arm, 1)
    assert first.outcome is Outcome.INFRA
    assert not runner.is_done(task, arm, 1)
    (tmp_path / "control/down").unlink()
    # A second session would fail. The first one's work is graded instead, at no new cost.
    monkeypatch.setenv("AGENT", "raise SystemExit(1)")
    again = runner.run_trial(task, arm, 1)
    assert again.outcome is Outcome.RESOLVED, again.detail
    assert (again.started_at, again.usage) == (first.started_at, first.usage)
    assert read_rows(runner.out) == [again]


def test_changing_the_guards_costs_the_result(
    runner: Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    tamper = "open('../bundle/hooks.json', 'w').write('{}')"
    monkeypatch.setenv("AGENT", f"{SOLVE}\n{tamper}")
    row = runner.run_trial(runner.pack.tasks[0], runner.pack.arms[0], 1)
    assert (row.outcome, row.quality.invariant_violations) == (Outcome.UNRESOLVED, 1)
    assert "hooks.json changed" in row.detail


@pytest.mark.parametrize(
    ("swap", "why"),
    [
        ({"fail_to_pass": ("keep",)}, "already passes without the fix"),
        ({"fail_to_pass": ("absent",)}, "does not pass on the merged fix"),
        ({"hidden_test_files": ("value.txt",)}, "does not run without the fix"),
        ({"tests_need_the_fix_to_compile": True}, "nothing shows that its tests fail to compile"),
    ],
)
def test_a_task_that_proves_nothing_is_refused(
    runner: Runner, swap: dict[str, tuple[str, ...]], why: str
) -> None:
    runner, task = changed(runner, swap)
    with pytest.raises(UnusableTaskError, match=why):
        runner.reference(task)


def test_a_task_without_a_regression_test_that_runs_is_refused(runner: Runner) -> None:
    git("checkout", "-q", "--detach", runner.pack.tasks[0].base, cwd=runner.clone)
    shas: list[str] = []
    for value, name, word in (("old keep", "keep", "SKIP"), ("new keep", "fixed", "new")):
        (runner.clone / "value.txt").write_text(value)
        (runner.clone / f"tests/{name}.txt").write_text(word)
        git("add", "-A", cwd=runner.clone)
        git("commit", "-q", "-m", name, cwd=runner.clone)
        shas.append(git("rev-parse", "HEAD", cwd=runner.clone))
    runner, task = changed(runner, {"base": shas[0], "gold": shas[1]})
    with pytest.raises(UnusableTaskError, match="no test passes before and after"):
        runner.reference(task)


@pytest.mark.parametrize("path", ["src/parser.py", "latest.py", "src/contest/a.py"])
def test_a_file_with_the_fix_cannot_pose_as_a_test(runner: Runner, path: str) -> None:
    task = runner.pack.tasks[0].model_dump() | {"hidden_test_files": (path,)}
    with pytest.raises(ValueError, match="not named like a test file"):
        type(runner.pack.tasks[0]).model_validate(task)


def test_a_name_that_two_tests_have_is_refused(runner: Runner) -> None:
    (runner.clone / "tests/other::fixed.txt").write_text("new")
    git("add", "-A", cwd=runner.clone)
    git("commit", "--amend", "-q", "-m", "two", cwd=runner.clone)
    gold = git("rev-parse", "HEAD", cwd=runner.clone)
    runner, task = changed(runner, {"gold": gold})
    with pytest.raises(UnusableTaskError, match=r"fixed could be pkg::fixed or pkg::other::fixed"):
        runner.reference(task)


def test_a_submission_leaves_the_runners_clone_alone(runner: Runner, tmp_path: Path) -> None:
    before = git("status", "--porcelain", "--branch", cwd=runner.clone)
    work = tmp_path / "work"
    work.mkdir()
    (work / "value.txt").write_text("x")
    (work / "secret-config").write_text("ours")
    task = runner.pack.tasks[0]
    sha = commit_tree(runner.clone, task.base, work, leave_out=("secret-config",))
    assert git("ls-tree", "-r", "--name-only", sha, cwd=runner.clone) == "value.txt"
    assert git("rev-parse", f"{sha}^", cwd=runner.clone) == task.base
    assert git("status", "--porcelain", "--branch", cwd=runner.clone) == before


def test_the_broker_answers_on_a_socket_that_ends_with_the_trial(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Both are longer than the path of a socket may be.
    place = tmp_path / ("a" * 120) / "bin"
    (tmp_path / ("t" * 120)).mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / ("t" * 120)))
    submission = Submission(tmp_path, "base", (), (), ("test",))
    # The broker refuses this operation before it needs a builder.
    builder = cast("Builder", None)
    with serve(builder, submission, place, sys.executable) as client:
        assert stat.S_IMODE((place / "build.sock").stat().st_mode) == 0o600
        asked = subprocess.run([client, "push"], capture_output=True, text=True, check=False)
    assert (asked.returncode, "use one of: test" in asked.stdout) == (2, True), asked.stderr
    assert sorted(path.name for path in place.iterdir()) == ["build"]
    late = subprocess.run([client, "test"], capture_output=True, text=True, check=False)
    assert (late.returncode, "no answer from the build broker" in late.stdout) == (3, True)
